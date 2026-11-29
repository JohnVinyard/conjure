from enum import Enum
import os
from os import PathLike
import sqlite3
import time
from typing import Callable, Iterable, Union
from urllib.parse import ParseResult, urlparse
import lmdb
import boto3
from shutil import rmtree
from conjure.timestamp import timestamp_id
from conjure.sqlite import SqliteConnections, write_transaction


def get_account_id():
    client = boto3.client("sts")
    return client.get_caller_identity()["Account"]


def ensure_bytes(value: Union[str, bytes, memoryview]) -> bytes:
    if isinstance(value, memoryview):
        return bytes(value)

    return value if isinstance(value, bytes) else value.encode()


def ensure_str(value: Union[str, bytes]) -> str:
    return value if isinstance(value, str) else value.decode()


def _content_type_str(content_type) -> Union[str, None]:
    # content types may be plain strings, or SupportedContentType members
    if content_type is None or isinstance(content_type, str):
        return content_type
    if isinstance(content_type, Enum):
        return content_type.value
    return str(content_type)


class Collection(object):
    def __init__(self):
        super().__init__()

    def content_length(self, key) -> int:
        raise NotImplementedError()

    def __contains__(self, key):
        raise NotImplementedError()

    def iter_prefix(self, start_key, prefix=None) -> Iterable[bytes]:
        raise NotImplementedError()

    def put(self, key: bytes, value: bytes, content_type: str):
        raise NotImplementedError()

    def __getitem__(self, key) -> bytes:
        raise NotImplementedError()

    def __delitem__(self, key):
        raise NotImplementedError()

    def public_uri(self, key) -> ParseResult:
        raise NotImplementedError()

    def feed(self, offset: Union[bytes, str] = None):
        raise NotImplementedError()
    
    @property
    def offset(self):
        raise NotImplementedError()
    
    def set_offset(self, offset):
        raise NotImplementedError()
    

class S3Collection(Collection):

    def __init__(self, bucket, is_public=False, cors_enabled=False):
        super().__init__()
        self.bucket = bucket
        self.client = boto3.client('s3')
        self.is_public = is_public
        self.cors_enabled = cors_enabled

        self._create_bucket()
    
    @property
    def offset(self):
        raise NotImplementedError()
    
    def set_offset(self, offset):
        raise NotImplementedError()

    def public_uri(self, key: Union[bytes, str]):
        if not self.is_public:
            raise NotImplementedError()

        uri = f'https://{self.bucket}.s3.amazonaws.com/{ensure_str(key)}'
        parsed = urlparse(uri)
        return parsed

    @property
    def acl(self):
        return 'public-read' if self.is_public else 'private'

    def content_length(self, key) -> int:
        try:
            resp = self.client.get_object_attributes(
                Bucket=self.bucket, 
                Key=ensure_str(key),
                ObjectAttributes=['ObjectSize'])
            return resp['ObjectSize']
        except self.client.exceptions.NoSuchKey:
            raise KeyError(key)
        except Exception:
            return 0

    def destroy(self, prefix: str = ''):
        # first, delete all keys with the provided prefix
        for key in self.iter_prefix(prefix):
            k = ensure_str(key)
            print(f'deleting key {k}')
            self.client.delete_object(Bucket=self.bucket, Key=k)

        if prefix == '':
            print(f'deleting bucket {self.bucket}')
            self.client.delete_bucket(Bucket=self.bucket)


    def _create_bucket(self):

        try:
            self.client.create_bucket(
                Bucket=self.bucket,
                ObjectOwnership='ObjectWriter')
            self.client.delete_public_access_block(
                Bucket=self.bucket,
                ExpectedBucketOwner=get_account_id())
            self.client.put_bucket_acl(
                Bucket=self.bucket,
                ACL=self.acl,
                ExpectedBucketOwner=get_account_id())
        except (
                self.client.exceptions.BucketAlreadyExists,
                self.client.exceptions.BucketAlreadyOwnedByYou):
            pass

        if self.cors_enabled:
            self.client.put_bucket_cors(
                Bucket=self.bucket,
                CORSConfiguration={
                    'CORSRules': [
                        {
                            'AllowedMethods': ['GET', 'HEAD'],
                            'AllowedOrigins': ['*'],
                            # browsers may send a preflight for the Range
                            # header, so it must be explicitly allowed
                            'AllowedHeaders': ['Range'],
                            # allow client-side code to read the headers
                            # needed to interpret partial (206) responses
                            'ExposeHeaders': [
                                'Accept-Ranges',
                                'Content-Range',
                                'Content-Length',
                                'Content-Encoding',
                                'ETag',
                            ],
                            'MaxAgeSeconds': 3000
                        }
                    ]
                }
            )

    def __contains__(self, key):
        try:
            # TODO: This could be a head request
            self[ensure_str(key)]
            return True
        except KeyError:
            return False

    def iter_prefix(self, start_key: Union[str, bytes], prefix: Union[None, bytes, str] = None) -> Iterable[bytes]:

        resp = self.client.list_objects_v2(
            Bucket=self.bucket,
            StartAfter=ensure_str(start_key),
            Prefix=ensure_str(prefix) if prefix is not None else '',
        )

        try:
            contents = resp['Contents']
        except KeyError:
            return

        while True:
            for content in contents:
                yield ensure_bytes(content['Key'])

            if resp['IsTruncated']:
                resp = self.client.list_objects_v2(
                    Bucket=self.bucket,
                    StartAfter=ensure_str(start_key),
                    Prefix=ensure_str(prefix) if prefix is not None else '',
                    ContinuationToken=resp['NextContinuationToken']
                )
                contents = resp['Contents']
            else:
                break
    
    def __delitem__(self, key):
        self.client.delete_object(
            Bucket=self.bucket,
            Key=ensure_str(key)
        )

    def put(self, key: Union[bytes, str], value: bytes, content_type: str):
        self.client.put_object(
            Bucket=self.bucket,
            Key=ensure_str(key),
            Body=value,
            ContentType=content_type,
            ACL=self.acl)

    def __getitem__(self, key: Union[str, bytes]) -> bytes:
        try:
            resp = self.client.get_object(
                Bucket=self.bucket, Key=ensure_str(key))
            return resp['Body'].read()
        except:
            raise KeyError(key)


class LmdbCollection(Collection):
    def __init__(
            self,
            path: PathLike,
            extract_base_key: Callable[[bytes], bytes] = None,
            default_database_name: str = 'data',
            build_feed:bool = True,
            port=None):

        super().__init__()

        # KLUDGE: Delimiter is configurable elsewhere, so this might cause problems
        self.extract_base_key = extract_base_key or (
            lambda x: ensure_bytes(ensure_str(x).split('_')[0]))
        self.path = path
        self.build_feed = build_feed
        self.env = lmdb.open(
            self.path,
            max_dbs=10,
            # https://stackoverflow.com/a/37311228/1015178
            map_size=int(10e11), # one terabyte
            writemap=True,
            map_async=True,
            metasync=True,
            lock=False
        )
        self._default_database_name = ensure_bytes(default_database_name)
        self._data = self.env.open_db(self._default_database_name)
        self._offsets = self.env.open_db(b'offsets')

        self._port = port

        if self.build_feed:
            self._feed = self.env.open_db(b'feed')
    
    def public_uri(self, key: Union[bytes, str]):
        # TODO: This should be a subclass defined in serve.py
        if self._port is None:
            raise NotImplementedError()
        base = ensure_str(self.extract_base_key(key))
        k = ensure_str(key)

        uri = f'http://localhost:{self._port}/functions/{base}/{k}'
        parsed = urlparse(uri)
        return parsed

    @property
    def offset(self):
        with self.env.begin(write=False, db=self._offsets) as txn:
            offset = txn.get(self._default_database_name, db=self._offsets)
            return offset
    
    def set_offset(self, offset, txn=None):
        if txn:
            offset = txn.put(self._default_database_name, offset, db=self._offsets)
            return offset
        
        with self.env.begin(write=True, db=self._offsets) as txn:
            offset = txn.put(self._default_database_name, offset, db=self._offsets)
            return offset
    
    def destroy(self):
        self.env.close()
        rmtree(self.path)

    def feed(self, offset: Union[bytes, str] = None):
        if not self.build_feed:
            raise NotImplementedError('This storage instance has no feed')
        
        final_offset = offset or ''
        prefix = self.extract_base_key(ensure_bytes(final_offset))

        for i, key in enumerate(self.iter_prefix(final_offset, db=self._feed, prefix=prefix)):

            with self.env.begin(buffers=True, write=False, db=self._feed) as txn:
                memoryview_value = txn.get(key)
                value = bytes(memoryview_value)
                # a tuple of (time-based id, key)
                output = {'timestamp': key, 'key': value}
                yield output

    def content_length(self, key) -> int:
        with self.env.begin(buffers=True, write=False, db=self._data) as txn:
            value = txn.get(ensure_bytes(key))
            if value is None:
                raise KeyError(key)

            return len(value)

    def __contains__(self, key: Union[str, bytes]):
        try:
            self[ensure_bytes(key)]
            return True
        except KeyError:
            return False

    def iter_prefix(
            self,
            start_key: Union[str, bytes],
            prefix: Union[str, bytes, None] = None,
            db=None):

        if db is None:
            db = self._data

        start_key = ensure_bytes(start_key)
        if prefix is not None:
            prefix = ensure_bytes(prefix)

        with self.env.begin(write=True, buffers=True, db=db) as txn:
            cursor = txn.cursor()
            cursor.set_range(start_key)

            it = cursor.iternext(keys=True, values=False)
            for key in it:
                key = ensure_bytes(key)
                if prefix is not None and not key.startswith(prefix):
                    break
                yield key

    def __delitem__(self, key: Union[str, bytes]):
        with self.env.begin(write=True, db=self._data) as txn:
            txn.delete(ensure_bytes(key))

    def put(self, key: Union[str, bytes], value: Union[str, bytes], content_type: str):
        with self.env.begin(write=True, buffers=True, db=self._data) as txn:
            key = ensure_bytes(key)
            txn.put(key, ensure_bytes(value))

            if self.build_feed:
                timestamp = timestamp_id()
                base_key = self.extract_base_key(key)
                feed_key = ensure_bytes(
                    f'{base_key.decode()}_{timestamp.decode()}')
                txn.put(feed_key, key, db=self._feed)
                self.set_offset(feed_key, txn=txn)


    def __getitem__(self, key):
        with self.env.begin(buffers=True, write=False, db=self._data) as txn:
            value = txn.get(ensure_bytes(key))
            if value is None:
                raise KeyError(key)
            return bytes(value)


class SqliteCollection(Collection):
    """
    A local collection backed by a single SQLite file, opened in WAL mode.

    Unlike LMDB, this is safe to share between multiple processes (e.g.
    gunicorn workers) without any special care:  each process (and thread)
    lazily opens its own connection, so a collection created before a fork
    keeps working in the child processes.  Readers never block, and writers
    are serialized by SQLite, waiting up to `timeout` seconds for the lock.

    Several logical collections can share one file, by passing a different
    `default_database_name` for each, which becomes its `namespace`.

    If `ttl` (in seconds) is provided, each value (and its feed entry)
    expires `ttl` seconds after it was last written.  Expired values are
    invisible to reads immediately, and are deleted from the file during
    subsequent writes, at most `_PURGE_BATCH_SIZE` rows at a time, so that no
    single write pays for a large backlog.  There is no background thread.
    The TTL applies to values written by this instance; values written
    without one never expire.

    If `size_limit_mb` is provided, the total size of the values in this
    collection's namespace is kept at or below that many megabytes (1 MB =
    2**20 bytes), by deleting the oldest values (and their feed entries) in
    the order they were written, first in, first out.  Rewriting a key counts
    as a new write, but reading one does not, so this is not an LRU cache.
    Only values are counted, not keys, feed entries or SQLite's own overhead,
    and space freed in the file is reused rather than returned to the
    filesystem.  Like the TTL, the limit is enforced by writes made through
    this instance, and a single value larger than the limit is rejected with
    a `ValueError`.

    Note that WAL mode does not work on network filesystems.
    """

    SCHEMA_VERSION = 3

    _BYTES_PER_MB = 2 ** 20

    # maximum number of expired rows (per table) deleted by a single write
    _PURGE_BATCH_SIZE = 1000

    # number of rows fetched per query when iterating, so that no read
    # transaction is held open while the caller consumes a generator
    _PAGE_SIZE = 256

    def __init__(
            self,
            path: PathLike,
            extract_base_key: Callable[[bytes], bytes] = None,
            default_database_name: str = 'data',
            build_feed: bool = True,
            port=None,
            timeout: float = 30,
            ttl: Union[float, None] = None,
            size_limit_mb: Union[float, None] = None):

        super().__init__()

        # KLUDGE: Delimiter is configurable elsewhere, so this might cause problems
        self.extract_base_key = extract_base_key or (
            lambda x: ensure_bytes(ensure_str(x).split('_')[0]))
        self.path = os.fspath(path)
        self.namespace = ensure_str(default_database_name)
        self.build_feed = build_feed
        self.timeout = timeout
        self._port = port

        if ttl is not None and ttl <= 0:
            raise ValueError(f'ttl must be a positive number of seconds, but was {ttl}')
        self.ttl = ttl

        if size_limit_mb is not None and size_limit_mb <= 0:
            raise ValueError(
                f'size_limit_mb must be a positive number of megabytes, but was {size_limit_mb}')
        self.size_limit_mb = size_limit_mb
        self.size_limit_bytes = None if size_limit_mb is None \
            else int(size_limit_mb * self._BYTES_PER_MB)

        self._connections = SqliteConnections(
            self.path, timeout=timeout, on_connect=self._create_schema)

        # create the schema eagerly, so configuration problems surface early
        self._connection

    @property
    def _connection(self) -> sqlite3.Connection:
        return self._connections.connection

    def _create_schema(self, conn: sqlite3.Connection):
        with write_transaction(conn) as c:
            version = c.execute('PRAGMA user_version').fetchone()[0]
            if version == self.SCHEMA_VERSION:
                return
            if version > self.SCHEMA_VERSION:
                raise RuntimeError(
                    f'{self.path} has schema version {version}, but this '
                    f'version of conjure only understands up to {self.SCHEMA_VERSION}')

            if version < 1:
                self._create_schema_v1(c)
            if version < 2:
                self._migrate_to_v2(c)
            if version < 3:
                self._migrate_to_v3(c)
            c.execute(f'PRAGMA user_version = {self.SCHEMA_VERSION}')

    @staticmethod
    def _create_schema_v1(c: sqlite3.Connection):
        c.execute('''
            CREATE TABLE IF NOT EXISTS data (
                namespace TEXT NOT NULL,
                key BLOB NOT NULL,
                value BLOB NOT NULL,
                content_type TEXT,
                PRIMARY KEY (namespace, key)
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS feed (
                namespace TEXT NOT NULL,
                feed_key BLOB NOT NULL,
                key BLOB NOT NULL,
                PRIMARY KEY (namespace, feed_key)
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS offsets (
                namespace TEXT PRIMARY KEY,
                offset BLOB NOT NULL
            )
        ''')

    @staticmethod
    def _migrate_to_v2(c: sqlite3.Connection):
        # expiration times, in seconds since the epoch.  NULL means "never"
        for table in ('data', 'feed'):
            c.execute(f'ALTER TABLE {table} ADD COLUMN expires_at REAL')
            c.execute(f'''
                CREATE INDEX IF NOT EXISTS {table}_expires_at
                ON {table} (expires_at) WHERE expires_at IS NOT NULL
            ''')

    @staticmethod
    def _migrate_to_v3(c: sqlite3.Connection):
        # write order within a namespace, for first-in, first-out eviction.
        # Existing rows keep (roughly) the order in which they were inserted
        c.execute('ALTER TABLE data ADD COLUMN seq INTEGER')
        c.execute('UPDATE data SET seq = rowid')
        c.execute('CREATE INDEX IF NOT EXISTS data_seq ON data (namespace, seq)')

        # so that the feed entries of evicted keys can be found
        c.execute('CREATE INDEX IF NOT EXISTS feed_by_key ON feed (namespace, key)')

        # the total size of each namespace's values, kept up to date by
        # triggers, so that it never has to be recomputed.  Note that rows
        # deleted by INSERT OR REPLACE don't fire delete triggers, so values
        # must be written with an upsert instead.
        c.execute('''
            CREATE TABLE IF NOT EXISTS sizes (
                namespace TEXT PRIMARY KEY,
                bytes INTEGER NOT NULL
            )
        ''')
        c.execute('''
            INSERT INTO sizes (namespace, bytes)
            SELECT namespace, SUM(length(value)) FROM data GROUP BY namespace
        ''')
        c.execute('''
            CREATE TRIGGER IF NOT EXISTS data_size_insert AFTER INSERT ON data
            BEGIN
                INSERT INTO sizes (namespace, bytes)
                VALUES (NEW.namespace, length(NEW.value))
                ON CONFLICT (namespace) DO UPDATE SET bytes = bytes + excluded.bytes;
            END
        ''')
        c.execute('''
            CREATE TRIGGER IF NOT EXISTS data_size_delete AFTER DELETE ON data
            BEGIN
                UPDATE sizes SET bytes = bytes - length(OLD.value)
                WHERE namespace = OLD.namespace;
            END
        ''')
        c.execute('''
            CREATE TRIGGER IF NOT EXISTS data_size_update AFTER UPDATE OF value ON data
            BEGIN
                UPDATE sizes SET bytes = bytes - length(OLD.value)
                WHERE namespace = OLD.namespace;
                UPDATE sizes SET bytes = bytes + length(NEW.value)
                WHERE namespace = NEW.namespace;
            END
        ''')

    @property
    def size_in_bytes(self) -> int:
        """
        The total size of the values stored in this namespace, including any
        that have expired, but haven't yet been deleted
        """
        row = self._connection.execute(
            'SELECT bytes FROM sizes WHERE namespace = ?',
            (self.namespace,)).fetchone()
        return 0 if row is None else row[0]

    def _evict(self, txn: sqlite3.Connection, keep: bytes):
        """
        Delete the oldest values in this namespace (other than `keep`), and
        their feed entries, until the namespace fits within the size limit
        """
        row = txn.execute(
            'SELECT bytes FROM sizes WHERE namespace = ?',
            (self.namespace,)).fetchone()
        excess = (0 if row is None else row[0]) - self.size_limit_bytes
        if excess <= 0:
            return

        evicted = []
        freed = 0
        cursor = txn.execute(
            '''
            SELECT key, length(value) FROM data
            WHERE namespace = ? AND key != ?
            ORDER BY seq
            ''',
            (self.namespace, keep))
        try:
            for key, size in cursor:
                evicted.append((self.namespace, key))
                freed += size
                if freed >= excess:
                    break
        finally:
            cursor.close()

        txn.executemany(
            'DELETE FROM data WHERE namespace = ? AND key = ?', evicted)
        txn.executemany(
            'DELETE FROM feed WHERE namespace = ? AND key = ?', evicted)

    # rows that haven't expired, given the current time as a parameter
    _LIVE = '(expires_at IS NULL OR expires_at > ?)'

    def _expires_at(self, now: float) -> Union[float, None]:
        return None if self.ttl is None else now + self.ttl

    def _purge_expired(self, txn: sqlite3.Connection, now: float):
        """
        Delete (a bounded number of) expired rows, from every namespace in
        this file, since expiration times are absolute
        """
        for table in ('data', 'feed'):
            txn.execute(
                f'''
                DELETE FROM {table} WHERE rowid IN (
                    SELECT rowid FROM {table}
                    WHERE expires_at IS NOT NULL AND expires_at <= ?
                    LIMIT {self._PURGE_BATCH_SIZE}
                )
                ''',
                (now,))

    def transaction(self):
        """
        A write transaction on this process's connection.  Everything
        executed within it is committed atomically, or not at all.
        """
        return self._connections.transaction()

    def public_uri(self, key: Union[bytes, str]):
        # TODO: This should be a subclass defined in serve.py
        if self._port is None:
            raise NotImplementedError()
        base = ensure_str(self.extract_base_key(key))
        k = ensure_str(key)

        uri = f'http://localhost:{self._port}/functions/{base}/{k}'
        parsed = urlparse(uri)
        return parsed

    @property
    def offset(self):
        row = self._connection.execute(
            'SELECT offset FROM offsets WHERE namespace = ?',
            (self.namespace,)).fetchone()
        return None if row is None else bytes(row[0])

    def set_offset(self, offset, txn: sqlite3.Connection = None):
        conn = txn or self._connection
        conn.execute(
            'INSERT OR REPLACE INTO offsets (namespace, offset) VALUES (?, ?)',
            (self.namespace, ensure_bytes(offset)))

    def close(self):
        """
        Close every connection this instance opened in the current process
        """
        self._connections.close()

    def destroy(self):
        self._connections.destroy()

    def _iter_range(
            self,
            table: str,
            key_column: str,
            columns: str,
            start_key: bytes,
            prefix: Union[bytes, None]) -> Iterable[tuple]:
        """
        Yield rows with key >= start_key, in key order, stopping at the first
        key that doesn't begin with prefix, if one is provided.
        """
        conn = self._connection
        query = f'''
            SELECT {key_column}, {columns} FROM {table}
            WHERE namespace = ? AND {key_column} {{op}} ? AND {self._LIVE}
            ORDER BY {key_column}
            LIMIT {self._PAGE_SIZE}
        '''

        op = '>='
        last = start_key
        while True:
            rows = conn.execute(
                query.format(op=op), (self.namespace, last, time.time())).fetchall()
            for row in rows:
                key = bytes(row[0])
                if prefix is not None and not key.startswith(prefix):
                    return
                yield (key, *row[1:])

            if len(rows) < self._PAGE_SIZE:
                return

            op = '>'
            last = bytes(rows[-1][0])

    def feed(self, offset: Union[bytes, str] = None):
        if not self.build_feed:
            raise NotImplementedError('This storage instance has no feed')

        final_offset = ensure_bytes(offset or '')
        prefix = self.extract_base_key(final_offset)

        rows = self._iter_range('feed', 'feed_key', 'key', final_offset, prefix)
        for feed_key, key in rows:
            yield {'timestamp': feed_key, 'key': bytes(key)}

    def content_length(self, key) -> int:
        row = self._connection.execute(
            f'SELECT length(value) FROM data WHERE namespace = ? AND key = ? AND {self._LIVE}',
            (self.namespace, ensure_bytes(key), time.time())).fetchone()
        if row is None:
            raise KeyError(key)
        return row[0]

    def __contains__(self, key: Union[str, bytes]):
        row = self._connection.execute(
            f'SELECT 1 FROM data WHERE namespace = ? AND key = ? AND {self._LIVE}',
            (self.namespace, ensure_bytes(key), time.time())).fetchone()
        return row is not None

    def iter_prefix(
            self,
            start_key: Union[str, bytes],
            prefix: Union[str, bytes, None] = None) -> Iterable[bytes]:

        prefix = None if prefix is None else ensure_bytes(prefix)
        rows = self._iter_range(
            'data', 'key', '1', ensure_bytes(start_key), prefix)
        for key, _ in rows:
            yield key

    def __delitem__(self, key: Union[str, bytes]):
        with self.transaction() as txn:
            txn.execute(
                'DELETE FROM data WHERE namespace = ? AND key = ?',
                (self.namespace, ensure_bytes(key)))

    def put(self, key: Union[str, bytes], value: Union[str, bytes], content_type: str):
        key = ensure_bytes(key)
        value = ensure_bytes(value)

        if self.size_limit_bytes is not None and len(value) > self.size_limit_bytes:
            raise ValueError(
                f'A value of {len(value)} bytes can never fit within this '
                f'collection\'s size limit of {self.size_limit_mb} MB '
                f'({self.size_limit_bytes} bytes)')

        with self.transaction() as txn:
            now = time.time()
            expires_at = self._expires_at(now)

            self._purge_expired(txn, now)

            # an upsert rather than INSERT OR REPLACE, so that the triggers
            # maintaining the namespace's size always fire
            txn.execute(
                '''
                INSERT INTO data
                    (namespace, key, value, content_type, expires_at, seq)
                VALUES (?, ?, ?, ?, ?, (
                    SELECT COALESCE(MAX(seq), 0) + 1 FROM data WHERE namespace = ?
                ))
                ON CONFLICT (namespace, key) DO UPDATE SET
                    value = excluded.value,
                    content_type = excluded.content_type,
                    expires_at = excluded.expires_at,
                    seq = excluded.seq
                ''',
                (
                    self.namespace,
                    key,
                    value,
                    _content_type_str(content_type),
                    expires_at,
                    self.namespace
                ))

            if self.size_limit_bytes is not None:
                self._evict(txn, keep=key)

            if self.build_feed:
                timestamp = timestamp_id()
                base_key = self.extract_base_key(key)
                feed_key = ensure_bytes(
                    f'{base_key.decode()}_{timestamp.decode()}')
                txn.execute(
                    '''
                    INSERT INTO feed (namespace, feed_key, key, expires_at)
                    VALUES (?, ?, ?, ?)
                    ''',
                    (self.namespace, feed_key, key, expires_at))
                self.set_offset(feed_key, txn=txn)

    def __getitem__(self, key) -> bytes:
        row = self._connection.execute(
            f'SELECT value FROM data WHERE namespace = ? AND key = ? AND {self._LIVE}',
            (self.namespace, ensure_bytes(key), time.time())).fetchone()
        if row is None:
            raise KeyError(key)
        return bytes(row[0])


class LocalCollectionWithBackup(Collection):
    def __init__(
            self,
            local_path,
            remote_bucket,
            is_public=False,
            local_backup=False,
            cors_enabled=False,
            local_collection_class=LmdbCollection):

        super().__init__()
        self.local_backup = local_backup

        self._local = local_collection_class(local_path)

        if isinstance(self.local_backup, Collection):
            self._remote = local_backup
        elif self.local_backup:
            self._remote = local_collection_class(f'{local_path}_backup')
        else:
            self._remote = S3Collection(
                remote_bucket, is_public=is_public, cors_enabled=cors_enabled)
    
    @property
    def offset(self):
        return self._local.offset


    def set_offset(self, offset):
        self._local.set_offset(offset)
    
    def feed(self, offset: Union[bytes, str] = None):
        return self._local.feed(offset)

    def content_length(self, key) -> int:
        try:
            return self._local.content_length(key)
        except KeyError:
            return self._remote.content_length(key)

    def public_uri(self, key) -> ParseResult:
        return self._remote.public_uri(key)

    def destroy(self):
        self._local.destroy()
        if self.local_backup:
            self._remote.destroy()

    def __delitem__(self, key):
        del self._local[key]
        del self._remote[key]

    def iter_prefix(self, start_key, prefix=None) -> Iterable[bytes]:
        # KLUDGE: What if we're starting from scratch on a new local machine
        # and the remote has everything?
        return self._local.iter_prefix(start_key, prefix)

    def __contains__(self, key):
        try:
            self[key]
            return True
        except KeyError:
            return False

    def __getitem__(self, key) -> bytes:
        # first, try local
        try:
            return self._local[key]
        except KeyError:
            pass

        # then, try remote.  write to local
        # if the key is in the remote collection
        resp = self._remote[key]

        # KLUDGE: This works, for now, but there should be
        # another database mapping key -> content_type and
        # a method for reading the value + metadata on the
        # local storage instance
        self._local.put(key, resp, content_type=None)
        return resp

    def put(self, key: Union[str, bytes], value: Union[str, bytes], content_type: str):
        self._local.put(key, value, content_type)
        self._remote.put(key, value, content_type)
