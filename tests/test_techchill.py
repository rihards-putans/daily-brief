import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

def test_landing_page_renders():
    """Landing page GET / returns 200 and contains the Telegram CTA."""
    import player
    player.app.config['TESTING'] = True
    client = player.app.test_client()
    resp = client.get('/')
    assert resp.status_code == 200
    assert b't.me/MyBriefingByRPBot' in resp.data

def test_landing_page_has_qr_img_when_file_exists(tmp_path, monkeypatch):
    """Landing page embeds QR img tag when qr.png exists."""
    import player
    fake_qr = tmp_path / 'qr.png'
    fake_qr.write_bytes(b'PNG')
    monkeypatch.setattr(player, 'qr_path', str(fake_qr))
    player.app.config['TESTING'] = True
    client = player.app.test_client()
    resp = client.get('/')
    assert b'qr.png' in resp.data

def test_landing_page_no_qr_img_when_file_missing(tmp_path, monkeypatch):
    """Landing page omits QR img tag when qr.png does not exist."""
    import player
    monkeypatch.setattr(player, 'qr_path', str(tmp_path / 'nonexistent.png'))
    player.app.config['TESTING'] = True
    client = player.app.test_client()
    resp = client.get('/')
    assert b'static/qr.png' not in resp.data


def test_all_imports_ok():
    """Smoke test: all modules import without error."""
    import bot, aggregator, scriptwriter, scheduler, database, tts, player
    assert True
