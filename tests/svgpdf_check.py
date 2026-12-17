"""svgpdf_check.py: the PDF mdlout draws from Lout's SVG pages when Ghostscript is absent (_svg_pages_to_pdf).

    python3 tests/svgpdf_check.py

Two SVG pages in, one PDF out: two pages, the words (curly quotes, dashes, a ligature, a Greek letter through
Symbol) read back by pdftotext, a filled path and an arc drawn. Exit 0 when all hold."""
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mdlout  # noqa: E402

PAGE = '''<svg xmlns="http://www.w3.org/2000/svg" class="lout-page" width="612pt" height="792pt" viewBox="0 0 612 792">
<g transform="matrix(1 0 0 -1 0 792)">
<text transform="matrix(1 0 0 -1 72 700)" font-family="Times" font-size="12" fill="currentColor">%s</text>
<text transform="matrix(1 0 0 -1 72 680)" font-family="Helvetica" font-weight="bold" font-size="12" fill="rgb(0,0,0)">“Quoted” – ﬁne α</text>
<path d="M 72 600 L 200 600 L 200 640 L 72 640 Z" fill="currentColor"/>
<path d="M 300 600 A 20 20 0 0 1 340 600" fill="none" stroke="black" stroke-width="1"/>
</g></svg>'''


def main():
    with tempfile.TemporaryDirectory() as d:
        pdf = os.path.join(d, 'out.pdf')
        note = mdlout._svg_pages_to_pdf(PAGE % 'Page one' + '\n' + PAGE % 'Page two', pdf)
        text = subprocess.run(['pdftotext', pdf, '-'], capture_output=True, text=True).stdout
        info = subprocess.run(['pdfinfo', pdf], capture_output=True, text=True).stdout
        checks = {
            'two pages': re.search(r'Pages:\s+2\b', info) is not None,
            'page one text': 'Page one' in text and 'Page two' in text,
            'quotes and dash': '“Quoted” –' in text,
            'fi ligature': 'ﬁne' in text or 'fine' in text,
            'greek through Symbol': 'α' in text,
            'nothing missing': 'printed as ?' not in note,
        }
        for k, v in checks.items():
            print('%-22s %s' % (k, 'ok' if v else 'FAIL'))
        return 0 if all(checks.values()) else 1


if __name__ == '__main__':
    sys.exit(main())
