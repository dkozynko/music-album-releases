import html
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import lastfm_sync
from test_discogs import page, release, summary

import update
from test_update import observation, wiki_payload, bandcamp_document
from test_postrocknation import FixtureClient, PROFILE, pages, profile
from postrocknation import collect_postrocknation


class OriginTests(unittest.TestCase):
    def test_only_exact_origin_tokens_or_tags_match(self):
        for value in ('Moscow, Russia', 'RU', 'Russia', 'Российская Федерация', 'Росія', 'RussiaN Federation'):
            self.assertTrue(update.from_russia(observation(artist_location=value)), value)
        for tag in ('Russia', 'Russian', 'россия'):
            self.assertTrue(update.from_russia(observation(lastfm_artist_tags=[tag])))
        for tag in ('Russian Circles', 'Belorussian', 'come to russia', 'Russian Black Metal', 'Brussels', 'Kyiv'):
            self.assertFalse(update.from_russia(observation('Russian Circles', 'Москва', lastfm_artist_tags=[tag])))
        self.assertFalse(update.from_russia(observation('Гурт', 'Пісні', country='Russia')))
        self.assertFalse(update.from_russia(observation(artist_location='Helsinki, Finland', lastfm_artist_tags=['russian'])))

    def test_wiki_uses_the_named_column_and_keeps_origin_across_imports(self):
        payload = wiki_payload('<tr><td>Jan 1</td><td>Band</td><td>Album</td><td>Moscow, Russian Federation</td></tr>')
        row = update.parse_reddit(payload, 2026)[0]
        self.assertTrue(update.from_russia(row))
        saved = update.merge_catalog([row])
        again = update.merge_catalog([observation('Band', 'Album')], saved)
        self.assertTrue(update.from_russia(again[0]))
        payload['data']['content_html'] = payload['data']['content_html'].replace('Hails from', 'Label')
        self.assertFalse(update.from_russia(update.parse_reddit(payload, 2026)[0]))

    def test_bandcamp_uses_the_artist_not_a_label(self):
        doc = bandcamp_document('16 Oct 2026 00:00:00 GMT')
        for owner, expected in [('Example Act', True), ('Label', False)]:
            data = html.escape(json.dumps({'name':owner}), quote=True)
            row = update.parse_bandcamp_album(doc + f'<div data-band="{data}"></div>'
                '<span class="location secondaryText">Moscow, Russia</span>', 'https://ex.bandcamp.com/album/a')
            self.assertEqual(update.from_russia(row), expected)

    def test_profile_origin_and_musicbrainz_artist_country(self):
        data = pages()
        data[PROFILE] = profile() + '<div><span>Origin:</span><span>Russia</span></div>'
        rows, errors = collect_postrocknation(FixtureClient(data), {2025, 2026})
        self.assertFalse(errors)
        self.assertTrue(update.from_russia(rows[0]))
        group = {'id':'abc', 'title':'Album', 'primary-type':'Album','tags':[{'name':'post-rock'}],
                 'artist-credit':[{'name':'Band','artist':{'country':'RU'}}]}
        self.assertTrue(update.from_russia(update.parse_musicbrainz({'release-groups':[group]}, 2026)[0]))

    def test_verified_origin_and_market_survive_partial_import(self):
        source = observation(source_ids=['bandcamp:33'], artist_location='Helsinki, Finland',
                             location_source='Bandcamp', discogs_countries=['Germany'])
        correction = dict(source_id='bandcamp:33', artist_location='Russia', source_url='https://example.org/band')
        saved = update.merge_catalog([source], corrections=[correction])
        rows = update.merge_catalog([source], saved)
        self.assertEqual(update.russia_evidence(rows[0]), 'Correction')
        self.assertEqual(rows[0]['discogs_countries'], ['Germany'])
        corrected = dict(correction, artist_location='Canada')
        source.update(lastfm_artist_tags=['russian'])
        self.assertFalse(update.from_russia(update.merge_catalog([source], corrections=[corrected])[0]))
        with self.assertRaises(ValueError):
            update.validate_corrections([dict(source_id='bandcamp:33', artist_location='Russia')])

    def test_discogs_country_for_standalone_and_original_editions(self):
        row = update.parse_discogs_release(release(country='Russia'), 2026)
        self.assertTrue(update.from_russia(row))
        self.assertEqual(row['artist_location'], '')
        for other, expected in [
            (summary(2, 10, country='Germany'), False),
            (summary(2, 10, country='Germany', format=['Album', 'Reissue']), True),
            (summary(2, 10, country='Worldwide'), True),
        ]:
            client = Mock()
            client.get.side_effect = [json.dumps(page([summary(1, 10, country='Russia'), other])),
                                      json.dumps(release(10))]
            rows, errors = update.collect_discogs(client, {2026})
            self.assertFalse(errors)
            self.assertEqual(update.from_russia(rows[0]), expected)
        client = Mock()
        client.get.side_effect = [json.dumps(page([
            summary(1, 10, country='Russia', format=['Album', 'Repress']),
            summary(2, 10, country='Sweden')])), json.dumps(release(10))]
        rows, errors = update.collect_discogs(client, {2026})
        self.assertFalse(errors)
        self.assertEqual(rows[0]['discogs_countries'], ['Sweden'])
        self.assertFalse(update.from_russia(rows[0]))

    def test_discogs_masterless_search_country_if_details_are_incomplete(self):
        client = Mock()
        client.get.side_effect = [json.dumps(page([summary(8, country='Russia')])), json.dumps(release(8))]
        rows, errors = update.collect_discogs(client, {2026})
        self.assertFalse(errors)
        self.assertTrue(update.from_russia(rows[0]))
        self.assertEqual(client.get.call_count, 2)

    def test_all_outputs_and_repeat_import_from_another_source(self):
        rows = update.merge_catalog([observation('Hidden', 'Record', discogs_countries=['Russia']),
                                     observation('Visible', 'Release')])
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            self.assertNotIn('Hidden', update.render_html(2026, rows))
            self.assertNotIn('Hidden', update.render_markdown(2026, rows))
            update.write_catalog(out, rows, {2026})
            before = {f.name:f.read_bytes() for f in out.iterdir()}
            for ext in ('csv','md','html'):
                text = (out / ('2026.'+ext)).read_text()
                self.assertIn('Visible', text)
                self.assertNotIn('Hidden', text)
                self.assertNotIn('Exclude Russia', text)
            self.assertFalse((out/'2026.ru.csv').exists())
            source = out/'input.json'
            source.write_text(json.dumps([observation('Hidden', 'Record', source_ids=['sputnikmusic:999'])]))
            self.assertEqual(update.main(['--input', str(source), '--output-dir', td, '--year', '2026']), 0)
            self.assertEqual([r['artist'] for r in update.read_catalog(out)], ['Visible'])
            self.assertEqual(before, {key:(out/key).read_bytes() for key in before})

    def test_lastfm_refresh_can_exclude_a_previously_unknown_artist(self):
        rows = update.merge_catalog([observation('New Band', 'Album')])
        def enrich(rows, *args, **kwargs):
            rows[0]['lastfm_artist_tags'] = ['russian']
            return []
        with tempfile.TemporaryDirectory() as td, patch('lastfm.enrich', side_effect=enrich):
            out = Path(td)
            update.write_catalog(out, rows, {2026})
            self.assertEqual(lastfm_sync.refresh(out, out, missing_only=True), ({2026}, []))
            self.assertEqual(update.read_catalog(out), [])
            self.assertEqual(update.load_list(out/'excluded.json')[0]['artist'], 'New Band')
