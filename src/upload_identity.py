"""关联本地文件与上传凭据；仅在当前资质卡范围内验证，不全局跳过文件。"""

from dataclasses import dataclass
import hashlib
import base64
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .errors import PageFlowError

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class UploadReceipt:
    path: Path
    sha256: str
    server_id: str

    @classmethod
    def from_response(cls, path: Path, response):
        payload = response.json()
        identifier = payload.get("data") if isinstance(payload, dict) else None
        if (response.status != 200 or not isinstance(payload, dict) or payload.get("status") != 0
                or not isinstance(identifier, str) or not identifier.strip()):
            raise PageFlowError("上传接口缺少成功文件标识，停止，不重复上传")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return cls(path.resolve(), digest, identifier)


def verify_file_identities(receipts, actual_ids, *, description):
    expected = [receipt.server_id for receipt in receipts]
    # 不同本地内容不能被同一个服务端文件标识替代。
    identities = {}
    for receipt in receipts:
        previous = identities.setdefault(receipt.server_id, receipt.sha256)
        if previous != receipt.sha256:
            raise PageFlowError(f"{description}：不同源文件返回同一文件标识，停止，不重复上传")
    if actual_ids != expected:
        raise PageFlowError(f"{description}：页面文件身份与上传凭据不一致，存在重复、缺失或顺序错配")


def preview_files(card):
    """读取已渲染的真实预览 URL；PDF 从同一预览组件的公开 props 读取。"""
    return card.locator('.preview-list-li').evaluate_all("""items => items.map((item, index) => {
        const img = item.querySelector('img');
        const link = item.querySelector('a[href]');
        let url = img?.getAttribute('src') || link?.getAttribute('href');
        if (!url) {
            // FilePreview 的图片之外的文件没有 href，但 props.filelist 保存相同 URL。
            for (let node = item; node && !url; node = node.parentElement) {
                for (let c = node.__vueParentComponent; c && !url; c = c.parent) {
                    const files = c.props?.filelist;
                    if (Array.isArray(files)) url = files[index]?.url;
                }
            }
        }
        if (!url) return {id: null, url: null, ready: false};
        const parsed = new URL(url, document.baseURI);
        return {id: parsed.searchParams.get('filename'), url: parsed.href,
                ready: !img || (img.complete && img.naturalWidth > 0)};
    })""")


def saved_request_payload(response):
    try:
        payload = response.request.post_data_json
    except Exception:
        payload = None
    if not isinstance(payload, dict):
        payload = {key: values[-1] for key, values in
                   parse_qs(response.request.post_data or '', keep_blank_values=True).items()}
    return payload


def saved_request_has_files(response, receipts):
    payload = saved_request_payload(response)
    return payload.get('upload_file') == ','.join(item.server_id for item in receipts)


def verify_saved_request(response, receipts, evidence):
    """检查页面实际发出的保存内容；不构造或输出动态请求参数。"""
    payload = saved_request_payload(response)
    value = payload.get('upload_file')
    if not isinstance(value, str):
        raise PageFlowError('保存请求缺少文件身份，停止当前公司')
    verify_file_identities(receipts, value.split(','), description='保存请求')
    if (payload.get('evidence_url') or '').strip() != evidence:
        raise PageFlowError('保存请求中的举证链接与输入不一致，停止当前公司')


def fetch_preview_sha256(page, item, timeout, *, label):
    """读取页面预览地址的原始内容并返回 SHA-256；只允许 fkzhunru 来源。"""
    parsed = urlsplit(item['url'] or '')
    if parsed.scheme not in ('https', 'http') or parsed.hostname != 'fkzhunru.baidu.com':
        raise PageFlowError('无法安全识别资质预览来源，停止文件内容核验')
    try:
        result = page.evaluate("""async ({url, timeout}) => {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), timeout);
            try {
                const response = await fetch(url, {cache:'no-store', signal:controller.signal});
                if (response.status !== 200) return {status: response.status};
                const bytes = new Uint8Array(await response.arrayBuffer());
                let binary = '';
                for (let i=0; i<bytes.length; i+=8192)
                    binary += String.fromCharCode(...bytes.subarray(i, i+8192));
                return {status: response.status, body: btoa(binary)};
            } finally {clearTimeout(timer);}
        }""", {'url': item['url'], 'timeout': timeout})
        LOGGER.info('文件[%s]：预览地址返回 HTTP %s', label, result['status'])
        if result['status'] != 200:
            raise PageFlowError(f'文件“{label}”预览访问失败（HTTP {result["status"]}）')
        return hashlib.sha256(base64.b64decode(result['body'])).hexdigest()
    except PageFlowError:
        raise
    except Exception:
        raise PageFlowError(f'文件“{label}”预览读取失败') from None


def verify_preview_content(page, receipts, files, timeout):
    """读取页面已使用的文件 URL，核对原始内容；不使用 URL 相同证明内容相同。"""
    verify_file_identities(receipts, [item['id'] for item in files], description='文件内容核验')
    for receipt, item in zip(receipts, files):
        actual = fetch_preview_sha256(page, item, timeout, label=receipt.path.name)
        if actual != receipt.sha256:
            raise PageFlowError(
                f'文件“{receipt.path.name}”：页面上的文件内容与本地文件不一致'
                '（可能是本地文件已更新，或服务端转换了文件），停止当前公司'
            )


def plan_saved_file_reuse(saved_hashes, local_files):
    """按内容匹配已保存文件与本地输入，不依赖文件名或顺序。

    saved_hashes：页面已保存文件按页面顺序的 SHA-256。
    local_files：[(path, sha256)]，按输入顺序。
    返回 (kept, stale, missing)：kept 为 [(页面序号, path, sha256)]，按页面顺序；
    stale 为内容在本地找不到对应的页面序号；missing 为本地未被匹配的 [(path, sha256)]，按输入顺序。
    """
    claimed = set()
    kept, stale = [], []
    for page_index, digest in enumerate(saved_hashes):
        match = next((i for i, (_, local) in enumerate(local_files)
                      if i not in claimed and local == digest), None)
        if match is None:
            stale.append(page_index)
        else:
            claimed.add(match)
            kept.append((page_index, local_files[match][0], digest))
    missing = [item for i, item in enumerate(local_files) if i not in claimed]
    return kept, stale, missing
