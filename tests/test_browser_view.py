import csv
import json
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
import tempfile
import unittest

from test_update import observation, updater


class BrowserViewTests(unittest.TestCase):
    def test_release_column_limits_github_preview_and_preserves_full_hover_text(self):
        m = updater()
        artist = 'A very long artist name with "quotes" & <symbols>'
        album = 'An even longer album title that should remain available on hover'
        row = m.merge_catalog([observation(artist=artist, album=album)])[0]
        class Identity(HTMLParser):
            def __init__(self, document):
                super().__init__()
                self.title, self.visible = None, ''
                self.inside = False
                self.feed(document)
            def handle_starttag(self, tag, attrs):
                if tag == 'span' and dict(attrs).get('title'):
                    self.title = dict(attrs)['title']
                    self.inside = True
            def handle_data(self, text):
                if self.inside:
                    self.visible += text
            def handle_endtag(self, tag):
                if tag == 'span':
                    self.inside = False
        for kind, document in [('md', m.render_markdown(2026, [row])), ('html', m.render_html(2026, [row]))]:
            with self.subTest(kind=kind):
                identity = Identity(document)
                self.assertEqual(identity.title, artist + ' — ' + album)
                if kind == 'md':
                    self.assertLessEqual(len(identity.visible), 40)
                    self.assertTrue(identity.visible.endswith('…'))
                    self.assertIn(' — ', identity.visible)
                    self.assertIn('An even longer', identity.visible)
                else:
                    self.assertEqual(identity.visible, identity.title)
                self.assertIn('Release', document)

    def test_previous_style_first_csv_migrates_without_losing_tags_or_dates(self):
        m = updater()
        row = m.merge_catalog([observation(styles=['Post Rock'], lastfm_artist_tags=['ambient', 'post-rock'])],
                              added_on='2026-11-24')[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / '2026.csv'
            with path.open('w', newline='') as stream:
                writer = csv.DictWriter(stream, fieldnames=m.STYLE_FIRST_FIELDS, extrasaction='ignore')
                writer.writeheader()
                writer.writerow({key: json.dumps(value) if isinstance(value, list) else value for key, value in row.items()})
            saved = m.read_catalog(root)
            m.write_catalog(root, saved, {2026})
            self.assertEqual(m.read_catalog(root), saved)
            with path.open(newline='') as stream:
                header = next(csv.reader(stream))
            self.assertLess(header.index('lastfm_artist_tags'), header.index('styles'))
            self.assertEqual(header[header.index('lastfm_artist_tags') + 1], 'lastfm_listeners')
            for extension in ('md', 'html'):
                document = path.with_suffix('.' + extension).read_text()
                self.assertLess(document.index('Last.fm artist tags'), document.index('Styles'))
                self.assertIn('ambient, post-rock', document)
                self.assertIn('Post Rock', document)

    def test_long_tags_and_styles_have_a_markdown_preview_and_keep_the_full_value(self):
        m = updater()
        suffix = ' with "quotes" & <brackets> and many more words than fit in the table with the other columns on screen'
        tags = ['ambient', 'a very long tag' + suffix]
        styles = ['Post Rock', 'a very long style' + suffix]
        row = m.merge_catalog([observation(lastfm_artist_tags=tags, styles=styles)])[0]
        markdown = m.render_markdown(2026, [row])
        html = m.render_html(2026, [row])
        for field, phrase, css_class in (('lastfm_artist_tags', 'a very long tag', 'lastfm-tags'),
                                         ('styles', 'a very long style', 'style-tags')):
            with self.subTest(field=field):
                full = ', '.join(row[field])
                escaped = re.search(rf'<span title="([^"]*{phrase}[^"]*)">([^<]*)</span>', markdown)
                self.assertIsNotNone(escaped)
                self.assertEqual(unescape(escaped[1]), full)
                visible = unescape(escaped[2])
                self.assertGreater(len(visible), 50)
                self.assertLessEqual(len(visible), 100)
                self.assertTrue(visible.endswith('…'))
                span = re.search(rf'<span class="{css_class}" title="([^"]*)">([^<]*)</span>', html)
                self.assertIsNotNone(span)
                self.assertEqual(unescape(span[1]), full)
                self.assertEqual(unescape(span[2]), full)

    def test_standalone_view_preserves_escaped_values_and_year_navigation(self):
        m = updater()
        row = m.merge_catalog([observation(artist='A < B', album='<script>not code</script>',
                                          lastfm_artist_tags=['ambient & drone'], lastfm_listeners='12345')])[0]
        document = m.render_html(2026, [row], {2025, 2026})
        self.assertIn('Last.fm listeners', document)
        self.assertIn('12,345', document)
        self.assertIn('12,345', m.render_markdown(2026, [row]))
        self.assertNotIn('<script>', document)
        self.assertIn('A &lt; B', document)
        self.assertIn('&lt;script&gt;not code&lt;/script&gt;', document)
        self.assertIn('ambient &amp; drone', document)
        self.assertIn('href="2025.html"', document)
        self.assertIn('href="2026.csv" download', document)
        self.assertIn('aria-current="page">2026', document)


if __name__ == '__main__':
    unittest.main()
