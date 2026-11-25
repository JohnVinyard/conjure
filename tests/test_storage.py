import sqlite3
from unittest.mock import patch
from unittest import TestCase
from urllib.parse import urlparse
from uuid import uuid4 as v4
from conjure.storage import LmdbCollection, LocalCollectionWithBackup, SqliteCollection
import logging
import multiprocessing
from conjure.contenttype import SupportedContentType

logging.getLogger('boto3').setLevel(logging.CRITICAL)
logging.getLogger('botocore').setLevel(logging.CRITICAL)
logging.getLogger('nose').setLevel(logging.CRITICAL)
logging.getLogger('s3transfer').setLevel(logging.CRITICAL)


class TestExploratory(TestCase):
    collection_class = LmdbCollection

    @classmethod
    def setUpClass(cls) -> None:
        cls.content_type = 'text/plain'
        cls.path = v4().hex
        cls.bucket_name = 'conjure-test'
        cls.db = LocalCollectionWithBackup(
            f'tests/tmp/{cls.path}',
            remote_bucket=cls.bucket_name,
            is_public=True,
            cors_enabled=True,
            local_collection_class=cls.collection_class)
    
    def test_can_delete(self):
        key = v4().hex
        value = b'Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.'
        self.db.put(key, value, self.content_type)

        self.assertIn(key, self.db)
        self.assertIn(key, self.db._remote)
        
        del self.db[key]
        
        self.assertNotIn(key, self.db)
        self.assertNotIn(key, self.db._remote)
        

    def test_supports_public_uri(self):
        key = v4().hex
        value = b'Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.'
        self.db.put(key, value, self.content_type)

        self.assertEqual(
            urlparse(f'https://conjure-test.s3.amazonaws.com/{key}'),
            self.db.public_uri(key))

    def exists_after_write(self):
        key = v4().hex
        value = b'Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.'
        self.db.put(key, value, self.content_type)

        self.assertIn(key, self.db)
        self.assertIn(key, self.db._remote)

    def test_read_after_write(self):
        key = v4().hex
        value = b'Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt ut labore et dolore magna aliqua.'
        self.db.put(key, value, self.content_type)

        read = self.db[key]
        self.assertEqual(read, value)

        read = self.db._remote[key]
        self.assertEqual(read, value)

    def test_iter_keys(self):
        keys = [v4().hex.encode() for _ in range(10)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        read_keys = list(filter(lambda x: x in keys, self.db.iter_prefix('')))

        self.assertEqual(set(keys), set(read_keys))

        backup_keys = list(
            filter(lambda x: x in keys, self.db._remote.iter_prefix('')))

        self.assertEqual(set(backup_keys), set(read_keys))


class TestStorage(TestCase):
    collection_class = LmdbCollection

    def setUp(self) -> None:
        self.content_type = 'application/text-plain'
        self.path = v4().hex
        self.backup_path = v4().hex
        self.backup = self.collection_class(f'tests/tmp/{self.backup_path}')
        self.db = LocalCollectionWithBackup(
            f'tests/tmp/{self.path}',
            remote_bucket=None,
            is_public=False,
            local_backup=self.backup,
            local_collection_class=self.collection_class)

    def tearDown(self) -> None:
        self.db.destroy()

    def test_does_not_support_public_uri(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        self.assertRaises(NotImplementedError, lambda: self.db.public_uri(key))

    def test_writes_go_to_both_databases(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        self.assertIn(key, self.db._local)
        self.assertIn(key, self.backup)

    def test_read_after_write(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        read = self.db[key]
        self.assertEqual(read, value)
    
    
    def test_can_delete(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        read = self.db[key]
        self.assertEqual(read, value)
        
        del self.db[key]
        
        self.assertNotIn(key, self.db)

    def test_reads_from_backup(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        del self.db._local[key]

        read = self.db[key]

        self.assertEqual(read, value)

    def test_writes_to_local_on_backup_read(self):
        key = b'key'
        value = b'value'
        self.db.put(key, value, self.content_type)

        del self.db._local[key]

        read = self.db[key]
        self.assertEqual(read, value)
        self.assertIn(key, self.db._local)

    def test_iter_keys(self):
        keys = [v4().hex.encode() for _ in range(10)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        read_keys = list(filter(lambda x: x in keys, self.db.iter_prefix('')))

        self.assertEqual(set(keys), set(read_keys))

    def test_correct_number_of_keys(self):
        n_keys = 20

        read_keys = list(self.db.iter_prefix(''))
        self.assertEqual(0, len(read_keys))

        keys = [v4().hex.encode() for _ in range(n_keys)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        read_keys = list(self.db.iter_prefix(''))
        self.assertEqual(n_keys, len(read_keys))

    def test_feed_has_correct_number_of_items(self):
        keys = [v4().hex.encode() for _ in range(10)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        feed_items = list(self.db.feed(offset=''))
        self.assertEqual(10, len(feed_items))
    
    def test_feed_can_handle_offset_of_none(self):
        keys = [v4().hex.encode() for _ in range(10)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        feed_items = list(self.db.feed())
        self.assertEqual(10, len(feed_items))
    

    def test_feed_respects_offset(self):
        base_key = v4().hex

        keys = [f'{base_key}_{v4().hex}' for _ in range(10)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        feed_items = list(self.db.feed())
        self.assertEqual(10, len(feed_items))

        middle = feed_items[5]['timestamp']
        truncated_feed = list(self.db.feed(offset=middle))

        self.assertEqual(5, len(truncated_feed))


class SqliteTestExploratory(TestExploratory):
    collection_class = SqliteCollection


class SqliteTestStorage(TestStorage):
    collection_class = SqliteCollection


def _write_keys(path: str, worker: int, n_keys: int):
    db = SqliteCollection(path)
    for i in range(n_keys):
        key = f'worker{worker}_{i}'.encode()
        db.put(key, key * 100, 'application/octet-stream')
    db.close()


def _write_and_read_keys(db: SqliteCollection, worker: int, n_keys: int, failures):
    # note that db was opened in the parent process, before the fork
    for i in range(n_keys):
        key = f'worker{worker}_{i}'.encode()
        db.put(key, key, 'application/octet-stream')
        if db[key] != key:
            failures.put((worker, i))


class SqliteCollectionTests(TestCase):

    def setUp(self) -> None:
        self.path = f'tests/tmp/{v4().hex}.sqlite'
        self.db = SqliteCollection(self.path)
        self.content_type = 'text/plain'

    def tearDown(self) -> None:
        self.db.destroy()

    def test_missing_key_raises_key_error(self):
        self.assertRaises(KeyError, lambda: self.db[b'missing'])
        self.assertRaises(KeyError, lambda: self.db.content_length(b'missing'))
        self.assertNotIn(b'missing', self.db)

    def test_accepts_str_and_bytes_keys(self):
        self.db.put('key', 'value', self.content_type)
        self.assertEqual(b'value', self.db[b'key'])
        self.assertIn('key', self.db)
        self.assertIn(b'key', self.db)

    def test_content_length(self):
        self.db.put(b'key', b'x' * 1234, self.content_type)
        self.assertEqual(1234, self.db.content_length(b'key'))

    def test_overwrite_replaces_value(self):
        self.db.put(b'key', b'first', self.content_type)
        self.db.put(b'key', b'second', self.content_type)
        self.assertEqual(b'second', self.db[b'key'])
        self.assertEqual(1, len(list(self.db.iter_prefix(''))))

    def test_deleting_missing_key_does_not_raise(self):
        del self.db[b'missing']

    def test_iter_prefix_is_ordered_and_respects_prefix(self):
        for key in [b'b_2', b'a_1', b'b_1', b'c_1', b'b_3']:
            self.db.put(key, key, self.content_type)

        self.assertEqual(
            [b'b_1', b'b_2', b'b_3'],
            list(self.db.iter_prefix(b'b', prefix=b'b')))
        self.assertEqual(
            [b'b_2', b'b_3'],
            list(self.db.iter_prefix(b'b_2', prefix=b'b')))
        self.assertEqual(
            [b'a_1', b'b_1', b'b_2', b'b_3', b'c_1'],
            list(self.db.iter_prefix('')))

    def test_iter_prefix_pages_through_many_keys(self):
        n_keys = SqliteCollection._PAGE_SIZE * 3 + 7
        keys = sorted(f'{i:05d}'.encode() for i in range(n_keys))
        for key in keys:
            self.db.put(key, key, self.content_type)

        self.assertEqual(keys, list(self.db.iter_prefix('')))

    def test_can_write_while_iterating(self):
        n_keys = SqliteCollection._PAGE_SIZE * 2
        for i in range(n_keys):
            self.db.put(f'a_{i:05d}', b'value', self.content_type)

        count = 0
        for key in self.db.iter_prefix('a', prefix='a'):
            # this would deadlock if iteration held the write lock
            self.db.put(b'b_' + key, b'value', self.content_type)
            count += 1

        self.assertEqual(n_keys, count)
        self.assertEqual(n_keys, len(list(self.db.iter_prefix('b', 'b'))))

    def test_feed_records_writes_in_order(self):
        keys = [f'func_{i}'.encode() for i in range(5)]
        for key in keys:
            self.db.put(key, key, self.content_type)

        feed = list(self.db.feed())
        self.assertEqual(keys, [item['key'] for item in feed])
        self.assertEqual(feed[-1]['timestamp'], self.db.offset)

    def test_offset_is_none_initially(self):
        self.assertIsNone(self.db.offset)

    def test_namespaces_sharing_a_file_are_isolated(self):
        other = SqliteCollection(
            self.path, default_database_name='other', build_feed=False)

        self.db.put(b'key', b'data value', self.content_type)
        other.put(b'key', b'other value', self.content_type)
        other.set_offset(b'some_offset')

        self.assertEqual(b'data value', self.db[b'key'])
        self.assertEqual(b'other value', other[b'key'])
        self.assertEqual(b'some_offset', other.offset)
        self.assertNotEqual(b'some_offset', self.db.offset)
        self.assertRaises(NotImplementedError, lambda: list(other.feed()))

        del other[b'key']
        self.assertIn(b'key', self.db)
        self.assertNotIn(b'key', other)
        other.close()

    def test_data_persists_after_reopening(self):
        self.db.put(b'key', b'value', self.content_type)
        self.db.close()

        reopened = SqliteCollection(self.path)
        self.assertEqual(b'value', reopened[b'key'])
        self.assertEqual(1, len(list(reopened.feed())))
        reopened.close()

    def test_failed_transaction_writes_nothing(self):
        def fail():
            with self.db.transaction() as txn:
                txn.execute(
                    "INSERT INTO data (namespace, key, value) VALUES (?, ?, ?)",
                    (self.db.namespace, b'key', b'value'))
                raise ValueError()

        self.assertRaises(ValueError, fail)
        self.assertNotIn(b'key', self.db)

    def test_rejects_newer_schema_version(self):
        with self.db.transaction() as txn:
            txn.execute(f'PRAGMA user_version = {SqliteCollection.SCHEMA_VERSION + 1}')
        self.db.close()

        self.assertRaises(RuntimeError, lambda: SqliteCollection(self.path))

    def test_supports_public_uri_when_port_is_provided(self):
        db = SqliteCollection(self.path, port=8888)
        self.assertEqual(
            urlparse('http://localhost:8888/functions/func/func_key'),
            db.public_uri(b'func_key'))
        db.close()

    def test_does_not_support_public_uri_without_port(self):
        self.assertRaises(NotImplementedError, lambda: self.db.public_uri(b'key'))

    def test_concurrent_writers_in_separate_processes(self):
        n_workers = 8
        n_keys = 50

        ctx = multiprocessing.get_context('spawn')
        processes = [
            ctx.Process(target=_write_keys, args=(self.path, i, n_keys))
            for i in range(n_workers)]
        for p in processes:
            p.start()
        for p in processes:
            p.join(60)
            self.assertEqual(0, p.exitcode)

        keys = list(self.db.iter_prefix(''))
        self.assertEqual(n_workers * n_keys, len(keys))
        for key in keys:
            self.assertEqual(key * 100, self.db[key])
        self.assertEqual(n_workers * n_keys, len(list(self.db.feed())))

    def test_collection_opened_before_fork_works_in_child_processes(self):
        # this mirrors gunicorn, which forks workers after the application,
        # and therefore its storage, has been created
        if 'fork' not in multiprocessing.get_all_start_methods():
            self.skipTest('fork is not available on this platform')

        self.db.put(b'before_fork', b'value', self.content_type)

        n_workers = 4
        n_keys = 50
        ctx = multiprocessing.get_context('fork')
        failures = ctx.Queue()
        processes = [
            ctx.Process(
                target=_write_and_read_keys,
                args=(self.db, i, n_keys, failures))
            for i in range(n_workers)]
        for p in processes:
            p.start()
        for p in processes:
            p.join(60)
            self.assertEqual(0, p.exitcode)

        self.assertTrue(failures.empty())
        self.assertEqual(
            n_workers * n_keys + 1, len(list(self.db.iter_prefix(''))))
        # the parent's connection is still usable after the children exit
        self.assertEqual(b'value', self.db[b'before_fork'])

    def test_stores_content_type(self):
        self.db.put(b'text', b'value', 'text/plain')
        self.db.put(b'audio', b'value', SupportedContentType.Audio)
        self.db.put(b'none', b'value', None)

        rows = dict(self.db._connection.execute(
            'SELECT key, content_type FROM data').fetchall())
        self.assertEqual('text/plain', rows[b'text'])
        self.assertEqual('audio/wav', rows[b'audio'])
        self.assertIsNone(rows[b'none'])


class FakeClock(object):
    def __init__(self, now: float = 1_000_000):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


class SqliteTtlTests(TestCase):

    def setUp(self) -> None:
        self.path = f'tests/tmp/{v4().hex}.sqlite'
        self.clock = FakeClock()
        patcher = patch('conjure.storage.time.time', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.db = SqliteCollection(self.path, ttl=10)
        self.content_type = 'text/plain'

    def tearDown(self) -> None:
        self.db.destroy()

    def _row_count(self, table: str) -> int:
        return self.db._connection.execute(
            f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def test_rejects_non_positive_ttl(self):
        self.assertRaises(ValueError, lambda: SqliteCollection(self.path, ttl=0))
        self.assertRaises(ValueError, lambda: SqliteCollection(self.path, ttl=-1))

    def test_value_is_readable_before_it_expires(self):
        self.db.put(b'func_key', b'value', self.content_type)
        self.clock.advance(9.9)

        self.assertEqual(b'value', self.db[b'func_key'])
        self.assertIn(b'func_key', self.db)
        self.assertEqual(5, self.db.content_length(b'func_key'))
        self.assertEqual([b'func_key'], list(self.db.iter_prefix('')))
        self.assertEqual(1, len(list(self.db.feed(b'func'))))

    def test_expired_value_is_invisible_without_any_write(self):
        self.db.put(b'func_key', b'value', self.content_type)
        self.clock.advance(10)

        self.assertRaises(KeyError, lambda: self.db[b'func_key'])
        self.assertNotIn(b'func_key', self.db)
        self.assertRaises(KeyError, lambda: self.db.content_length(b'func_key'))
        self.assertEqual([], list(self.db.iter_prefix('')))
        self.assertEqual([], list(self.db.feed(b'func')))

        # still physically present, until the next write
        self.assertEqual(1, self._row_count('data'))
        self.assertEqual(1, self._row_count('feed'))

    def test_expired_rows_are_deleted_by_the_next_write(self):
        self.db.put(b'func_old', b'value', self.content_type)
        self.clock.advance(11)
        self.db.put(b'func_new', b'value', self.content_type)

        self.assertEqual(1, self._row_count('data'))
        self.assertEqual(1, self._row_count('feed'))
        self.assertEqual([b'func_new'], list(self.db.iter_prefix('')))

    def test_unexpired_rows_survive_a_write(self):
        self.db.put(b'func_a', b'value', self.content_type)
        self.clock.advance(5)
        self.db.put(b'func_b', b'value', self.content_type)

        self.assertEqual(2, self._row_count('data'))
        self.assertEqual([b'func_a', b'func_b'], list(self.db.iter_prefix('')))

    def test_rewriting_a_key_refreshes_its_ttl(self):
        self.db.put(b'func_key', b'first', self.content_type)
        self.clock.advance(8)
        self.db.put(b'func_key', b'second', self.content_type)
        self.clock.advance(8)

        self.assertEqual(b'second', self.db[b'func_key'])
        # only the feed entry for the first write has expired
        self.assertEqual(1, len(list(self.db.feed(b'func'))))

    def test_values_written_without_ttl_never_expire(self):
        forever = SqliteCollection(self.path, default_database_name='forever')
        forever.put(b'func_key', b'value', self.content_type)
        self.clock.advance(1_000_000)
        self.db.put(b'func_other', b'value', self.content_type)

        self.assertEqual(b'value', forever[b'func_key'])
        forever.close()

    def test_writes_without_ttl_also_purge_expired_rows(self):
        self.db.put(b'func_key', b'value', self.content_type)
        self.clock.advance(11)

        forever = SqliteCollection(self.path, default_database_name='forever')
        forever.put(b'func_key', b'value', self.content_type)

        self.assertEqual(1, self._row_count('data'))
        forever.close()

    def test_expiration_survives_reopening_without_ttl(self):
        self.db.put(b'func_key', b'value', self.content_type)
        self.db.close()

        reopened = SqliteCollection(self.path)
        self.assertEqual(b'value', reopened[b'func_key'])
        self.clock.advance(10)
        self.assertNotIn(b'func_key', reopened)
        reopened.close()

    def test_a_single_write_purges_a_bounded_number_of_rows(self):
        n_keys = 25
        for i in range(n_keys):
            self.db.put(f'func_{i:03d}', b'value', self.content_type)
        self.clock.advance(11)

        with patch.object(SqliteCollection, '_PURGE_BATCH_SIZE', 10):
            self.db.put(b'func_new', b'value', self.content_type)
            self.assertEqual(n_keys - 10 + 1, self._row_count('data'))

            self.db.put(b'func_newer', b'value', self.content_type)
            self.db.put(b'func_newest', b'value', self.content_type)

        self.assertEqual(3, self._row_count('data'))
        self.assertEqual(3, self._row_count('feed'))

    def test_migrates_version_1_files(self):
        self.db.destroy()

        # a file written by the previous version of conjure
        conn = sqlite3.connect(self.path, isolation_level=None)
        SqliteCollection._create_schema_v1(conn)
        conn.execute(
            'INSERT INTO data (namespace, key, value) VALUES (?, ?, ?)',
            ('data', b'func_old', b'old value'))
        conn.execute('PRAGMA user_version = 1')
        conn.close()

        self.db = SqliteCollection(self.path, ttl=10)
        self.db.put(b'func_new', b'new value', self.content_type)
        self.clock.advance(10)

        version = self.db._connection.execute('PRAGMA user_version').fetchone()[0]
        self.assertEqual(SqliteCollection.SCHEMA_VERSION, version)
        # pre-existing values have no expiration
        self.assertEqual(b'old value', self.db[b'func_old'])
        self.assertNotIn(b'func_new', self.db)


class SqliteSizeLimitTests(TestCase):

    # a limit of 100 bytes, expressed in megabytes
    limit_bytes = 100
    limit_mb = limit_bytes / 2 ** 20

    def setUp(self) -> None:
        self.path = f'tests/tmp/{v4().hex}.sqlite'
        self.db = SqliteCollection(self.path, size_limit_mb=self.limit_mb)
        self.content_type = 'text/plain'

    def tearDown(self) -> None:
        self.db.destroy()

    def _put(self, key, size: int, db: SqliteCollection = None):
        (db or self.db).put(key, b'x' * size, self.content_type)

    def _keys(self, db: SqliteCollection = None):
        return set(map(bytes, (db or self.db).iter_prefix('')))

    def _feed_keys(self, db: SqliteCollection = None):
        return [entry['key'] for entry in (db or self.db).feed(b'func')]

    def test_rejects_non_positive_size_limit(self):
        self.assertRaises(ValueError, lambda: SqliteCollection(self.path, size_limit_mb=0))
        self.assertRaises(ValueError, lambda: SqliteCollection(self.path, size_limit_mb=-1))

    def test_size_limit_is_specified_in_megabytes(self):
        db = SqliteCollection(self.path, default_database_name='mb', size_limit_mb=1.5)
        self.assertEqual(1.5 * 2 ** 20, db.size_limit_bytes)
        self.assertIsNone(SqliteCollection(self.path, default_database_name='none').size_limit_bytes)
        self.assertEqual(self.limit_bytes, self.db.size_limit_bytes)

    def test_size_in_bytes_tracks_writes_overwrites_and_deletes(self):
        self.assertEqual(0, self.db.size_in_bytes)
        self._put(b'func_a', 10)
        self._put(b'func_b', 20)
        self.assertEqual(30, self.db.size_in_bytes)

        self._put(b'func_a', 5)
        self.assertEqual(25, self.db.size_in_bytes)

        del self.db[b'func_b']
        self.assertEqual(5, self.db.size_in_bytes)

    def test_nothing_is_evicted_at_or_below_the_limit(self):
        for i in range(10):
            self._put(f'func_{i}', 10)

        self.assertEqual(100, self.db.size_in_bytes)
        self.assertEqual(10, len(self._keys()))

    def test_oldest_values_are_evicted_first(self):
        # written in an order unrelated to key order
        order = [b'func_c', b'func_a', b'func_d', b'func_b']
        for key in order:
            self._put(key, 30)

        # 120 bytes is over the limit, so the first value written is evicted
        self.assertEqual({b'func_a', b'func_d', b'func_b'}, self._keys())
        self.assertNotIn(b'func_c', self.db)
        self.assertEqual(90, self.db.size_in_bytes)

        self._put(b'func_e', 30)
        self.assertEqual({b'func_d', b'func_b', b'func_e'}, self._keys())

    def test_a_large_write_evicts_as_many_values_as_needed(self):
        for i in range(10):
            self._put(f'func_{i}', 10)

        self._put(b'func_big', 45)

        self.assertEqual(
            {f'func_{i}'.encode() for i in range(5, 10)} | {b'func_big'},
            self._keys())
        self.assertEqual(95, self.db.size_in_bytes)

    def test_rewriting_a_key_moves_it_to_the_back_of_the_queue(self):
        self._put(b'func_a', 30)
        self._put(b'func_b', 30)
        self._put(b'func_c', 30)
        self._put(b'func_a', 30)
        self._put(b'func_d', 30)

        self.assertEqual({b'func_c', b'func_a', b'func_d'}, self._keys())

    def test_growing_a_value_in_place_evicts_older_values(self):
        self._put(b'func_a', 40)
        self._put(b'func_b', 40)
        self._put(b'func_b', 70)

        self.assertEqual({b'func_b'}, self._keys())
        self.assertEqual(70, self.db.size_in_bytes)

    def test_reads_do_not_affect_eviction_order(self):
        self._put(b'func_a', 40)
        self._put(b'func_b', 40)
        self.db[b'func_a']
        self.assertIn(b'func_a', self.db)
        self._put(b'func_c', 40)

        self.assertEqual({b'func_b', b'func_c'}, self._keys())

    def test_feed_entries_of_evicted_values_are_deleted(self):
        self._put(b'func_a', 40)
        self._put(b'func_b', 40)
        self._put(b'func_b', 40)
        self._put(b'func_c', 40)

        self.assertEqual([b'func_b', b'func_b', b'func_c'], self._feed_keys())

    def test_offset_is_unaffected_by_eviction(self):
        self._put(b'func_a', 60)
        self._put(b'func_b', 60)
        feed = list(self.db.feed(b'func'))
        self.assertEqual(feed[-1]['timestamp'], self.db.offset)

    def test_a_value_exactly_at_the_limit_evicts_everything_else(self):
        self._put(b'func_a', 10)
        self._put(b'func_b', 10)
        self._put(b'func_c', 100)

        self.assertEqual({b'func_c'}, self._keys())
        self.assertEqual(100, self.db.size_in_bytes)

    def test_a_value_larger_than_the_limit_is_rejected_without_side_effects(self):
        self._put(b'func_a', 50)

        self.assertRaises(ValueError, lambda: self._put(b'func_b', 101))

        self.assertEqual({b'func_a'}, self._keys())
        self.assertEqual([b'func_a'], self._feed_keys())
        self.assertEqual(50, self.db.size_in_bytes)

    def test_limit_applies_per_namespace(self):
        other = SqliteCollection(
            self.path, default_database_name='other', size_limit_mb=self.limit_mb)
        unlimited = SqliteCollection(self.path, default_database_name='unlimited')

        for i in range(5):
            self._put(f'func_{i}', 30, db=other)
            self._put(f'func_{i}', 30, db=unlimited)
        self._put(b'func_mine', 100)

        self.assertEqual({b'func_mine'}, self._keys())
        self.assertEqual({b'func_2', b'func_3', b'func_4'}, self._keys(other))
        self.assertEqual(5, len(self._keys(unlimited)))
        self.assertEqual(150, unlimited.size_in_bytes)
        other.close()
        unlimited.close()

    def test_limit_is_enforced_only_by_writes_through_a_limited_instance(self):
        self._put(b'func_a', 60)

        unlimited = SqliteCollection(self.path)
        self._put(b'func_b', 60, db=unlimited)
        self.assertEqual({b'func_a', b'func_b'}, self._keys())

        self._put(b'func_c', 10)
        self.assertEqual({b'func_b', b'func_c'}, self._keys())
        unlimited.close()

    def test_eviction_order_is_shared_between_instances(self):
        second = SqliteCollection(self.path, size_limit_mb=self.limit_mb)
        self._put(b'func_a', 40)
        self._put(b'func_b', 40, db=second)
        self._put(b'func_c', 40)

        self.assertEqual({b'func_b', b'func_c'}, self._keys(second))
        second.close()

    def test_expired_values_purged_by_ttl_are_subtracted_from_the_size(self):
        clock = FakeClock()
        with patch('conjure.storage.time.time', clock):
            db = SqliteCollection(
                self.path, default_database_name='ttl',
                ttl=10, size_limit_mb=self.limit_mb)
            self._put(b'func_a', 60, db=db)
            clock.advance(11)
            self._put(b'func_b', 60, db=db)

            self.assertEqual(60, db.size_in_bytes)
            self.assertEqual({b'func_b'}, self._keys(db))
            db.close()

    def test_migrates_version_2_files(self):
        self.db.destroy()

        # a file written by the previous version of conjure
        conn = sqlite3.connect(self.path, isolation_level=None)
        SqliteCollection._create_schema_v1(conn)
        SqliteCollection._migrate_to_v2(conn)
        for key in (b'func_c', b'func_a', b'func_b'):
            conn.execute(
                'INSERT INTO data (namespace, key, value) VALUES (?, ?, ?)',
                ('data', key, b'x' * 30))
        conn.execute(
            'INSERT INTO data (namespace, key, value) VALUES (?, ?, ?)',
            ('other', b'func_z', b'x' * 7))
        conn.execute('PRAGMA user_version = 2')
        conn.close()

        self.db = SqliteCollection(self.path, size_limit_mb=self.limit_mb)
        version = self.db._connection.execute('PRAGMA user_version').fetchone()[0]
        self.assertEqual(SqliteCollection.SCHEMA_VERSION, version)
        self.assertEqual(90, self.db.size_in_bytes)
        self.assertEqual(7, SqliteCollection(self.path, default_database_name='other').size_in_bytes)

        # pre-existing values are evicted in the order they were inserted
        self._put(b'func_new', 30)
        self.assertEqual({b'func_a', b'func_b', b'func_new'}, self._keys())
