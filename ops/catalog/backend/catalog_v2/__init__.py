"""Bounded, read-only production adapter. Existing catalog routes remain unchanged."""
import json, os, threading, time, logging
from pathlib import Path
from collections import OrderedDict
from decimal import Decimal
from datetime import date, datetime
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from psycopg2.extras import RealDictCursor
from fastapi import Request, HTTPException
from fastapi.encoders import jsonable_encoder
from .queries import query_catalog
from .validation import params, BadRequest, ALLOWED
from .frames import read_frames

LOG = logging.getLogger(__name__)

class Catalog:
    def __init__(self, config):
        self.pool = ThreadedConnectionPool(1, 3, **{k: config[k] for k in ('host','port','dbname','user','password')}, connect_timeout=5)
        self.slots = threading.BoundedSemaphore(3)
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.inflight = {}
        self.data_dir = Path(os.environ.get('AHA_DATA_DIR', '/data/pub/p/aha/data'))

    def query(self, request):
        p = dict(request)
        if not self.slots.acquire(timeout=3):
            raise TimeoutError('catalog busy')
        connection = None
        try:
            connection = self.pool.getconn()
            connection.set_session(readonly=True)
            def q(sql, args=()):
                with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute(sql, args or None)
                    return [dict(row) for row in cursor.fetchall()] if cursor.description else []
            q("SET LOCAL statement_timeout='8000ms'")
            if p['route'] == '_frame-config':
                frames = q("SELECT work_id,frame_key FROM mu_frame WHERE frame_key<>''")
                styles = q('SELECT * FROM mu_frame_style ORDER BY sort,key')
                return {'frames': {r['work_id']: r['frame_key'] for r in frames}, 'styles': jsonable_encoder(styles, custom_encoder={Decimal: float})}
            if p['route'] == 'test-pool':
                album = self.data_dir / 'test_album.json'
                if album.exists():
                    data = json.loads(album.read_text())
                    values = data.get('items', data.get('codes', []))
                    p['_test_codes'] = [str(v.get('code','')) if isinstance(v,dict) else str(v) for v in values][:120]
            if p.get('special'):
                specials = q("SELECT rule,work_ids FROM mu_exhibition WHERE id=%s AND kind='special' AND public IS TRUE", [p['special']])
                if not specials:
                    raise BadRequest('unknown special')
                p['_special'] = specials[0]
            return query_catalog(p, q)
        finally:
            try:
                if connection is not None:
                    try:
                        connection.rollback()
                    finally:
                        self.pool.putconn(connection, close=bool(connection.closed))
            finally:
                self.slots.release()

    def read(self, path):
        p = params(path)
        if p['route'] == 'frame-catalog':
            return read_frames(p, self.query)
        # These depend on editor-managed state: never cache across saves.
        if p.get('special') or p['route'] == 'test-pool':
            return self.query(p)
        key = json.dumps(p, sort_keys=True)
        ttl = 300 if p['route'] in ('summary','averages','catalog-facets','rule-summary') else 120
        with self.lock:
            hit = self.cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                self.cache.move_to_end(key)
                return hit[1]
            waiter = self.inflight.get(key)
            owner = waiter is None
            if owner:
                waiter = self.inflight[key] = {'event': threading.Event(), 'error': None, 'data': None}
        if not owner:
            if not waiter['event'].wait(45):
                raise TimeoutError('shared read timeout')
            if waiter['error'] is not None:
                raise waiter['error']
            return waiter['data']
        try:
            data = self.query(p)
            waiter['data'] = data
            size = len(json.dumps(data, ensure_ascii=False, default=str).encode())
            with self.lock:
                if size <= 2*1024*1024:
                    self.cache[key] = (time.monotonic(), data, size)
                    self.cache.move_to_end(key)
                    while len(self.cache) > 128 or sum(v[2] for v in self.cache.values()) > 32*1024*1024:
                        self.cache.popitem(last=False)
            return data
        except Exception as error:
            waiter['error'] = error
            raise
        finally:
            with self.lock:
                self.inflight.pop(key, None)
                waiter['event'].set()


def install(app, config):
    expected = {'/' + route for route in ALLOWED}
    existing = {route.path for route in app.routes}
    if expected & existing:
        raise RuntimeError('catalog route conflict')
    service = Catalog(config)
    def read(request: Request):
        try:
            return service.read(str(request.url))
        except (BadRequest, ValueError, TypeError, KeyError):
            raise HTTPException(400, 'invalid catalog parameters') from None
        except psycopg2.errors.QueryCanceled:
            raise HTTPException(504, 'catalog query timeout') from None
        except TimeoutError:
            raise HTTPException(503, 'catalog busy; retry shortly') from None
        except Exception:
            # Never expose SQL arguments, credentials, or exception text to clients/logs.
            LOG.error('catalog read failed at %s', request.url.path)
            raise HTTPException(503, 'catalog temporarily unavailable') from None
    for route in sorted(expected):
        app.add_api_route(route, read, methods=['GET'], name='catalog_v2_' + route[1:])
    app.state.catalog_v2 = service
    app.add_event_handler('shutdown', service.pool.closeall)
