"""Kotak ketik chat (ui/chat/widgets.py: MultilineInput): paste selalu menjadi TEKS BIASA.

Regresi: Edge menaruh dua versi di clipboard saat menyalin URL dari address bar, yaitu teks biasa dan HTML yang
berisi hyperlink bertuliskan JUDUL halaman. QTextEdit memilih HTML, sehingga yang tampil adalah judul berwarna biru,
dan karena aplikasi mengirim toPlainText(), yang terkirim hanya judulnya, bukan URL-nya.

Membutuhkan PySide6; dijalankan tanpa layar (platform 'offscreen')."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtCore import QMimeData                  # noqa: E402
from PySide6.QtWidgets import QApplication            # noqa: E402

URL = "https://example.com/artikel?id=42&ref=x"
EDGE_HTML = f'<a href="{URL}">Judul Halaman - Contoh</a>'


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def box(qapp):
    from ui.chat.widgets import MultilineInput
    widget = MultilineInput()
    yield widget
    widget.deleteLater()


def _mime(html=None, text=None):
    mime = QMimeData()
    if html is not None:
        mime.setHtml(html)
    if text is not None:
        mime.setText(text)
    return mime


def test_edge_link_pastes_the_url_not_the_page_title(box):
    box.insertFromMimeData(_mime(html=EDGE_HTML, text=URL))
    assert box.toPlainText() == URL
    assert "href" not in box.toHtml()                 # tidak ada hyperlink tersembunyi / warna biru


def test_rich_text_from_word_or_web_loses_its_formatting(box):
    html = '<p style="color:red"><b>Tebal</b> dan <span style="font-size:30pt">besar</span></p>'
    box.insertFromMimeData(_mime(html=html, text="Tebal dan besar"))
    assert box.toPlainText() == "Tebal dan besar"
    fragments = []
    block = box.document().firstBlock()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragments.append(iterator.fragment().charFormat())
            iterator += 1
        block = block.next()
    assert fragments, "tidak ada teks yang masuk"
    for fmt in fragments:                              # tanpa tebal, tanpa ukuran khusus, tanpa warna, tanpa link
        assert fmt.fontWeight() == 400 and fmt.fontPointSize() == 0 and not fmt.isAnchor()
        assert fmt.foreground().style().name == "NoBrush"


def test_plain_text_paste_is_unchanged(box):
    box.insertFromMimeData(_mime(text="halo\ndunia"))
    assert box.toPlainText() == "halo\ndunia"


def test_html_only_clipboard_still_pastes_readable_text(box):
    """Sumber langka tanpa text/plain: jangan paste kosong."""
    box.insertFromMimeData(_mime(html=EDGE_HTML))
    assert box.toPlainText() == "Judul Halaman - Contoh"


def test_empty_html_only_clipboard_pastes_nothing_and_does_not_crash(box):
    box.insertFromMimeData(_mime(html="<p></p>"))
    assert box.toPlainText() == ""
    box.insertFromMimeData(QMimeData())
    assert box.toPlainText() == ""


def test_paste_goes_through_the_normal_clipboard_path_too(box, qapp):
    qapp.clipboard().setMimeData(_mime(html=EDGE_HTML, text=URL))
    box.paste()
    assert box.toPlainText() == URL


def test_sent_text_is_what_the_user_sees(box):
    """Yang dibaca composer lewat toPlainText() harus sama dengan yang tampil: URL, bukan judul."""
    box.insertFromMimeData(_mime(html=EDGE_HTML, text=URL))
    assert box.toPlainText().strip() == URL


def test_accept_rich_text_is_disabled(box):
    assert box.acceptRichText() is False


def test_paste_hook_still_replaces_text_before_insertion(box):
    """Fitur konversi path -> link UNC tidak boleh rusak oleh perubahan ini."""
    box.paste_hook = lambda text: "`\\\\192.168.1.5\\Document\\x`" if text.startswith("D:\\") else None
    box.insertFromMimeData(_mime(text="D:\\Document\\x"))
    assert box.toPlainText() == "`\\\\192.168.1.5\\Document\\x`"
    box.clear()
    box.insertFromMimeData(_mime(html=EDGE_HTML, text=URL))          # hook mengembalikan None: paste biasa
    assert box.toPlainText() == URL


def test_failing_paste_hook_falls_back_to_normal_paste(box):
    def broken(_text):
        raise RuntimeError("hook rusak")
    box.paste_hook = broken
    box.insertFromMimeData(_mime(text="tetap masuk"))
    assert box.toPlainText() == "tetap masuk"
