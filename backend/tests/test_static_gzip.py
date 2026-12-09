"""الواجهة تُرسل مضغوطة (gzip) بـETag و304، والملف الصغير/الثنائي/بلا Accept-Encoding يُرسل كما كان."""
import gzip
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import app as dash  # noqa: E402


def _client(tmp_path, monkeypatch):
    d = tmp_path / 'dist'
    d.mkdir()
    (d / 'index.html').write_text('<html>' + 'س' * 3000 + '</html>', encoding='utf-8')
    (d / 'big.js').write_text('var a = 1;\n' * 2000, encoding='utf-8')
    (d / 'tiny.js').write_text('1', encoding='utf-8')
    (d / 'pic.png').write_bytes(b'\x89PNG' + b'0' * 4000)
    monkeypatch.setattr(dash.os.path, 'dirname', lambda p: str(tmp_path))
    return dash.app.test_client(), d


def test_text_assets_are_gzipped_with_etag_and_304(tmp_path, monkeypatch):
    c, d = _client(tmp_path, monkeypatch)
    r = c.get('/big.js', headers={'Accept-Encoding': 'gzip, br'})
    assert r.status_code == 200 and r.headers['Content-Encoding'] == 'gzip' and 'Accept-Encoding' in r.headers['Vary']
    assert gzip.decompress(r.data) == (d / 'big.js').read_bytes() and len(r.data) < 2000
    assert r.headers['Content-Type'].startswith('application/javascript') and r.headers['Cache-Control'] == 'no-cache'
    again = c.get('/big.js', headers={'Accept-Encoding': 'gzip', 'If-None-Match': r.headers['ETag']})
    assert again.status_code == 304 and not again.data
    (d / 'big.js').write_text('var b = 2;\n' * 2500, encoding='utf-8')
    fresh = c.get('/big.js', headers={'Accept-Encoding': 'gzip', 'If-None-Match': r.headers['ETag']})
    assert fresh.status_code == 200 and b'var b' in gzip.decompress(fresh.data)


def test_index_fallback_is_gzipped_and_others_are_untouched(tmp_path, monkeypatch):
    c, d = _client(tmp_path, monkeypatch)
    r = c.get('/', headers={'Accept-Encoding': 'gzip'})
    assert r.headers.get('Content-Encoding') == 'gzip' and 'س' in gzip.decompress(r.data).decode('utf-8')
    assert c.get('/big.js').headers.get('Content-Encoding') is None          # بلا Accept-Encoding
    assert c.get('/tiny.js', headers={'Accept-Encoding': 'gzip'}).headers.get('Content-Encoding') is None
    png = c.get('/pic.png', headers={'Accept-Encoding': 'gzip'})
    assert png.headers.get('Content-Encoding') is None and png.data.startswith(b'\x89PNG')


def test_index_stamps_local_assets_and_stamped_files_are_immutable(tmp_path, monkeypatch):
    c, d = _client(tmp_path, monkeypatch)
    (d / 'v2s').mkdir()
    (d / 'v2s' / 'p.js').write_text('var p = 1;\n' * 2000, encoding='utf-8')
    (d / 'index.html').write_text('<html><link rel="stylesheet" href="a.css"><script src="big.js"></script><script src="v2s/p.js"></script>'
                                  '<script src="https://cdn.example/x.js"></script><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Cairo">'
                                  + 'س' * 3000 + '</html>', encoding='utf-8')
    dash._ASSET_VER.clear()
    html = gzip.decompress(c.get('/', headers={'Accept-Encoding': 'gzip'}).data).decode('utf-8')
    import re
    m = re.search(r'src="big\.js\?v=([0-9a-f]+)"', html)
    assert m and ('src="v2s/p.js?v=%s"' % m.group(1)) in html and ('href="a.css?v=%s"' % m.group(1)) in html
    assert 'src="https://cdn.example/x.js"' in html and 'css2?family=Cairo"' in html          # الخارجي لا يُمسّ
    r = c.get('/big.js?v=' + m.group(1), headers={'Accept-Encoding': 'gzip'})
    assert r.headers['Cache-Control'] == 'public, max-age=31536000, immutable' and r.headers['Content-Encoding'] == 'gzip'
    assert c.get('/big.js', headers={'Accept-Encoding': 'gzip'}).headers['Cache-Control'] == 'no-cache'
    assert c.get('/', headers={'Accept-Encoding': 'gzip'}).headers['Cache-Control'] == 'no-cache'


def test_new_shell_opens_from_memory_without_waiting_for_config():
    src = open(os.path.join(os.path.dirname(__file__), '..', '..', 'dashboard-cloud', 'index.html'), encoding='utf-8').read()
    body = src.split('function v2LoadFlag(cb){')[1].split('window.EP_BOOT=')[0]
    assert 'if(mem)fin(true);' in body and 'if(done&&mem&&!on){try{location.reload();}catch(e){}return;}' in body
