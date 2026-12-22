"""续传已保存草稿：内容不一致的文件以本地为准删除并重新上传，一致的保留。

本地页面夹具 + 无头 Chrome；上传接口保存真实文件内容，预览地址返回已保存内容。
"""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

from src.errors import PageFlowError
from src.models import Expiry, Qualification, QualificationType
from src.new_audit_qualification import NewAuditQualificationPage
from src.upload_identity import plan_saved_file_reuse


def svg(color):
    return f'<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"><rect width="2" height="2" fill="{color}"/></svg>'


@pytest.fixture(scope='module')
def browser():
    with sync_playwright() as p:
        instance = p.chromium.launch(channel='chrome', headless=True)
        yield instance
        instance.close()


PAGE = '''<section><div class=form-card style="width:500px;height:300px">
  <input type=file><input id=evidence value="proof"><span id=status>已保存待送审</span>
  <div class=preview-container><span class=file-count></span><div id=files></div></div>
  </div></section><script>
  window.ids=IDS;window.deletes=[];
  function render(){document.querySelector('#files').innerHTML=ids.map(id=>
    '<div class=preview-list-li><img src="/permit/web/permit/getlicepic?filename='+id+'"><button class=delete-btn data-id="'+id+'">x</button></div>').join('');
    document.querySelector('.file-count').textContent=ids.length+'/9';
    document.querySelectorAll('.delete-btn').forEach(b=>b.onclick=()=>{
      deletes.push(b.dataset.id);ids=ids.filter(x=>x!==b.dataset.id);render();});}
  const card=document.querySelector('.form-card');
  card.__vueParentComponent={subTree:{el:card},exposed:{handleSubmit:()=>fetch('/permit/web/permit/submitlice',
    {method:'POST',headers:{'Content-Type':'application/json'},
     body:JSON.stringify({upload_file:ids.join(','),evidence_url:document.querySelector('#evidence').value})})}};
  card.querySelector('input[type=file]').onchange=async e=>{
    const body=await e.target.files[0].arrayBuffer();
    const r=await fetch('/permit/web/permit/savelicepic',{method:'POST',body});
    ids.push((await r.json()).data);render();};
  render();
  </script>'''


def run(browser, tmp_path, *, saved, local, fail_preview=None):
    """saved: 页面已保存 [(id, color)]；local: 本地文件颜色列表（按输入顺序）。"""
    store = {key: svg(color).encode() for key, color in saved}
    files = []
    for i, color in enumerate(local, 1):
        path = tmp_path / f'{i}.jpg'
        path.write_text(svg(color))
        files.append(path)
    uploads, saves = [], []
    page = browser.new_page()

    def serve(route):
        url = route.request.url
        if url.endswith('/savelicepic'):
            key = f'new-{len(uploads) + 1}'
            uploads.append(key)
            store[key] = route.request.post_data_buffer
            route.fulfill(json={'status': 0, 'data': key})
        elif url.endswith('/submitlice'):
            saves.append(route.request.post_data_json)
            route.fulfill(json={'status': 0})
        elif '/getlicepic?' in url:
            key = parse_qs(urlsplit(url).query)['filename'][0]
            if key == fail_preview:
                route.fulfill(status=404, body='')
            else:
                route.fulfill(content_type='image/svg+xml', body=store[key])
        else:
            route.fulfill(body='test')

    page.route('**/*', serve)
    page.goto('https://fkzhunru.baidu.com/test')
    page.set_content(PAGE.replace('IDS', json.dumps([key for key, _ in saved])))
    qualification = Qualification(index_name='资质1', qualification_no='', qualification_name='',
                                  expiry=Expiry(permanent=False), evidence_url='proof', files=tuple(files))
    view = NewAuditQualificationPage(page, timeout=3000)
    return page, view, QualificationType('推广审查', (qualification,)), files, uploads, saves


def upload(view, page, qualification_type):
    view._upload_type_in(qualification_type, 0, lambda: page.locator('section'), resume_existing=True)


def test_replaces_only_changed_middle_file(browser, tmp_path):
    page, view, qt, files, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-2', 'blue'), ('file-3', 'green')],
        local=['red', 'yellow', 'green'])
    try:
        upload(view, page, qt)
        assert page.evaluate('deletes') == ['file-2']
        assert uploads == ['new-1']
        assert saves[-1] == {'upload_file': 'file-1,file-3,new-1', 'evidence_url': 'proof'}
        receipts = view._saved_file_receipts[(0, 0)]
        assert [r.server_id for r in receipts] == ['file-1', 'file-3', 'new-1']
        assert [r.path.name for r in receipts] == ['1.jpg', '3.jpg', '2.jpg']
        assert view._saved_uploads[(0, 0)] == tuple(p.resolve() for p in files)
    finally:
        page.close()


def test_all_changed_files_are_replaced(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-2', 'blue')], local=['black', 'white'])
    try:
        upload(view, page, qt)
        assert page.evaluate('deletes') == ['file-2', 'file-1']  # 从后向前删除
        assert uploads == ['new-1', 'new-2']
        assert saves[-1]['upload_file'] == 'new-1,new-2'
    finally:
        page.close()


def test_changed_file_plus_new_file_partial_resume(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-2', 'blue')], local=['red', 'yellow', 'green'])
    try:
        upload(view, page, qt)
        assert page.evaluate('deletes') == ['file-2']
        assert uploads == ['new-1', 'new-2']
        assert saves[-1]['upload_file'] == 'file-1,new-1,new-2'
        assert [r.path.name for r in view._saved_file_receipts[(0, 0)]] == ['1.jpg', '2.jpg', '3.jpg']
    finally:
        page.close()


def test_extra_saved_file_deleted_and_saved_without_upload(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-9', 'pink'), ('file-2', 'blue')],
        local=['red', 'blue'])
    try:
        upload(view, page, qt)
        assert page.evaluate('deletes') == ['file-9']
        assert uploads == []
        # 没有补传时必须显式保存，删除才会落库
        assert saves == [{'upload_file': 'file-1,file-2', 'evidence_url': 'proof'}]
    finally:
        page.close()


def test_reordered_identical_content_is_kept_without_changes(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-3', 'green'), ('file-1', 'red'), ('file-2', 'blue')],
        local=['red', 'blue', 'green'])
    try:
        upload(view, page, qt)
        assert page.evaluate('deletes') == []
        assert uploads == [] and saves == []
    finally:
        page.close()


def test_unreadable_saved_preview_stops_before_any_delete(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-2', 'blue')], local=['red', 'yellow'],
        fail_preview='file-1')
    try:
        with pytest.raises(PageFlowError, match='预览访问失败'):
            upload(view, page, qt)
        assert page.evaluate('deletes') == []
        assert uploads == saves == []
    finally:
        page.close()


def test_missing_delete_button_stops_without_upload(browser, tmp_path):
    page, view, qt, _, uploads, saves = run(
        browser, tmp_path, saved=[('file-1', 'red'), ('file-2', 'blue')], local=['red', 'yellow'])
    try:
        page.evaluate("document.querySelectorAll('.delete-btn').forEach(b => b.remove())")
        page.evaluate("render = () => {}")
        with pytest.raises(PageFlowError, match='删除按钮'):
            upload(view, page, qt)
        assert uploads == saves == []
    finally:
        page.close()


def test_plan_matches_by_content_and_handles_duplicates():
    kept, stale, missing = plan_saved_file_reuse(
        ['a', 'x', 'a', 'b'], [('p1', 'a'), ('p2', 'b'), ('p3', 'a'), ('p4', 'c')])
    assert kept == [(0, 'p1', 'a'), (2, 'p3', 'a'), (3, 'p2', 'b')]
    assert stale == [1]
    assert missing == [('p4', 'c')]
