import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lastfm
import update
from test_update import observation


class LastfmSyncTests(unittest.TestCase):
    def test_push_rejection_rebuilds_from_the_new_tip_without_force(self):
        import lastfm_sync

        tips = iter(['old', 'new'])
        snapshots, parents, pushes = [], [], []

        def fake_git(*args, index=None):
            if args[0] == 'rev-parse':
                return next(tips)
            if args[0] == 'ls-tree':
                return '2026.csv\nexcluded.json'
            if args[0] == 'show':
                return args[1].split(':')[0]
            if args[0] == 'commit-tree':
                parents.append(args[3])
                return args[3] + '-tagged'
            if args[0] == 'push':
                pushes.append(args)
                if len(pushes) == 1:
                    raise subprocess.CalledProcessError(1, args)
            if args[0] == 'ls-remote':
                return 'new\trefs/heads/main'
            return 'test'

        def fake_refresh(output, cache, *, missing_only):
            snapshots.append((output / '2026.csv').read_text().strip())
            self.assertTrue(missing_only)
            return {2026}, []

        with patch.object(lastfm_sync, 'git', side_effect=fake_git), patch.object(lastfm_sync, 'refresh', side_effect=fake_refresh):
            self.assertEqual(lastfm_sync.publish(missing_only=True), [])
        self.assertEqual(snapshots, ['old', 'new'])
        self.assertEqual(parents, snapshots)
        self.assertEqual(pushes, [('push', 'origin', f'{tip}-tagged:refs/heads/main') for tip in snapshots])

    def test_new_release_reuses_only_exact_artist_data_during_merge(self):
        saved = update.merge_catalog([observation('A+B', 'First', lastfm_artist_tags=['ambient'],
                                                  lastfm_listeners=0, styles=['Shoegaze'])])
        rows = update.merge_catalog([
            observation(' a+b ', 'Second', date='2025-01-02', styles=['Post Rock']),
            observation('AB', 'Other'),
        ], saved)
        second = next(r for r in rows if r['album'] == 'Second')
        self.assertEqual(second['lastfm_artist_tags'], ['ambient'])
        self.assertEqual(second['lastfm_listeners'], 0)
        self.assertEqual(second['styles'], ['Post Rock'])
        self.assertEqual(next(r for r in rows if r['artist'] == 'AB')['lastfm_artist_tags'], [])

    def test_push_queries_each_missing_metric_once_and_preserves_known_data(self):
        rows = update.merge_catalog([
            observation('Existing', 'First', lastfm_artist_tags=['folk'], lastfm_listeners=50),
            observation('New', 'Second', date='2025-10-10'),
            observation('NEW', 'Third'),
            observation('Missing tags', 'Fourth', lastfm_listeners=0),
            observation('Missing count', 'Fifth', lastfm_artist_tags=['metal']),
        ])
        with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ, LASTFM_API_KEY='test-value'), \
                patch('lastfm_api.ArtistTagsClient') as client:
            client.return_value.get_tags.return_value = ['post-rock']
            client.return_value.get_listeners.return_value = 456
            self.assertEqual(lastfm.enrich(rows, {2025, 2026}, Path(cache), missing_only=True), [])
            self.assertCountEqual([c.args[0].lower() for c in client.return_value.get_tags.call_args_list],
                                  ['missing tags', 'new'])
            self.assertCountEqual([c.args[0].lower() for c in client.return_value.get_listeners.call_args_list],
                                  ['missing count', 'new'])
        by_artist = {r['artist']:r for r in rows}
        self.assertEqual(by_artist['New']['lastfm_artist_tags'], ['post-rock'])
        self.assertEqual(by_artist['NEW']['lastfm_listeners'], 456)
        self.assertEqual(by_artist['Existing']['lastfm_artist_tags'], ['folk'])
        self.assertEqual(by_artist['Missing tags']['lastfm_listeners'], 0)
        self.assertEqual(by_artist['Missing count']['lastfm_artist_tags'], ['metal'])

    def test_retry_uses_the_latest_catalog_and_cached_responses(self):
        from lastfm_sync import refresh
        with tempfile.TemporaryDirectory() as base, patch.dict(os.environ, LASTFM_API_KEY='test-value'), \
                patch('lastfm_api.ArtistTagsClient') as client:
            client.return_value.get_tags.return_value = ['post-rock']
            client.return_value.get_listeners.return_value = 456
            root = Path(base)
            output, cache = root/'catalog', root/'cache'
            rows = update.merge_catalog([observation('First', 'Earlier')])
            update.write_catalog(output, rows, [2026])
            refresh(output, cache, missing_only=True)
            concurrent = update.merge_catalog([observation('Other', 'Just added')], rows)
            concurrent[0]['styles'] = ['Post-Metal']
            update.write_catalog(output, concurrent, [2026])
            refresh(output, cache, missing_only=True)
            final = update.read_catalog(output)
            self.assertEqual([r['artist'] for r in final], ['First', 'Other'])
            self.assertEqual(final[0]['styles'], ['Post-Metal'])
            self.assertEqual(client.return_value.get_tags.call_count, 2)
            self.assertEqual(client.return_value.get_listeners.call_count, 2)
            for ext in ('csv', 'md', 'html'):
                text = (output / ('2026.' + ext)).read_text()
                self.assertIn('Just added', text)
                self.assertIn('post-rock', text)
                self.assertIn('456', text)
