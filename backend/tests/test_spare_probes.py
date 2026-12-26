"""Deterministic scheduler tests. No network or media processes."""

import threading
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.stream.concurrent_stream_limiter import AccountStreamLimiter, SmartStreamScheduler
from apps.stream.probe_admission import ProbeAdmission
from apps.udi.manager import UDIManager


def source(sid, account):
    return {'id': sid, 'url': f'https://example.test/{sid}', 'm3u_account_id': account}


def success(sid):
    return {'stream_id': sid, 'status': 'OK'}


class Inventory:
    limits = {1: 1, 2: 2, 3: 1, 4: 1}
    resolve_profile_stream_url = UDIManager.resolve_profile_stream_url

    def __init__(self):
        self.viewers = Counter()

    def get_playing_stream_ids(self):
        return set()

    def get_m3u_account_by_id(self, aid):
        profiles = [
            {'id': pid, 'is_active': True, 'max_streams': 1, 'name': f'Route {pid}',
             'search_pattern': r'^(https?://.+)$', 'replace_pattern': f'$1?profile={pid}'}
            for pid in self.get_active_streams_count_per_profile(aid)
        ]
        return {'id': aid, 'max_streams': self.limits[aid], 'profiles': profiles}

    def get_active_streams_count_per_profile(self, aid):
        return {aid * 10 + i: self.viewers[aid * 10 + i] for i in range(self.limits[aid])}

    def get_active_streams_for_account(self, aid):
        return sum(self.get_active_streams_count_per_profile(aid).values())

    def get_active_streams_for_profile(self, pid):
        return self.viewers[pid]

    def get_stream_by_id(self, sid):
        return {'stream_stats': {'status': 'OK', 'resolution': '1920x1080'}}


@pytest.fixture
def scheduler():
    inventory = Inventory()
    limiter = AccountStreamLimiter(inventory)
    for aid, limit in inventory.limits.items():
        limiter.set_account_limit(aid, limit, profiles=inventory.get_m3u_account_by_id(aid)['profiles'])
    yield SmartStreamScheduler(limiter, global_limit=3)
    assert not any(limiter.account_checking_counts.values())
    assert not any(limiter.profile_checking_counts.values())
    assert not any(limiter.route_checking_counts.values())
    assert not limiter.viewer_preemption_claims
    assert not limiter.profile_reservations_by_token


def test_overlapping_account_waits_for_every_primary_then_uses_two_distinct_free_routes(scheduler):
    """Primary on the slow account holds one slot, two other slots open up."""
    slots = threading.BoundedSemaphore(3)
    both_spares = threading.Barrier(3, timeout=2)
    order = []
    routes = []
    progress = []
    transition = threading.RLock()

    def probe(stream_id, stream_url, **_):
        if stream_id in (1, 4, 5):
            if stream_id in (4, 5):
                routes.append(stream_url)
            both_spares.wait()
        return success(stream_id)

    def complete(done, total, row):
        order.append(('done', row['stream_id']))
        progress.append((row['stream_id'], done, total))

    results = scheduler.check_streams_with_limits(
        streams=[source(1, 1), source(2, 2), source(3, 2)],
        spare_streams=[source(1, 3), source(4, 2), source(4, 2), source(5, 2), source(6, 2)],
        check_function=probe, probe_slots=slots, capacity_transition_lock=transition,
        start_callback=lambda stream, profile: order.append(('start', stream['id'])),
        progress_callback=complete,
    )
    assert {row['stream_id']: row['status'] for row in results} == dict.fromkeys(range(1, 6), 'OK')
    assert all(row['stream_url'] == source(row['stream_id'], 1)['url'] for row in results)
    assert max(order.index(('done', sid)) for sid in (2, 3)) < order.index(('start', 4))
    assert order.count(('start', 4)) == 1
    assert {url.split('profile=')[1] for url in routes} == {'20', '21'}
    assert [(n, total) for sid, n, total in progress if sid < 4] == [(1, 3), (2, 3), (3, 3)]
    assert [n for sid, n, total in progress if sid >= 4] == [1, 2]
    assert all(slots.acquire(blocking=False) for _ in range(3))


def test_free_capacity_is_sampled_once_and_a_released_login_is_not_reused(scheduler):
    limiter = scheduler.account_limiter
    limiter.udi_manager.viewers[20] = 1
    limiter.get_available_slots = Mock(wraps=limiter.get_available_slots)
    finished = threading.Event()
    calls = []

    def probe(stream_id, stream_url, **_):
        calls.append(stream_url)
        if stream_id == 1:
            assert finished.wait(2)
        else:
            limiter.udi_manager.viewers[20] = 0
            finished.set()
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2), source(3, 2), source(4, 2)],
    )
    assert {row['stream_id']: row['status'] for row in rows} == {1: 'OK', 2: 'OK'}
    assert calls == ['https://example.test/1?profile=10', 'https://example.test/2?profile=21']
    limiter.get_available_slots.assert_called_once_with(2)


def test_primary_reserves_global_headroom_even_while_waiting_for_a_viewer(scheduler):
    scheduler.global_limit = 2
    scheduler.account_limiter.udi_manager.viewers[20] = 1
    scheduler.account_limiter.udi_manager.viewers[21] = 1
    spare = threading.Event()
    order = []

    def probe(stream_id, **_):
        if stream_id == 1:
            assert spare.wait(2)
        elif stream_id == 3:
            order.append('spare')
            spare.set()
        return success(stream_id)

    def progress(done, total, row):
        if row['stream_id'] == 2:
            order.append(row['status'])

    results = scheduler.check_streams_with_limits(
        [source(1, 1), source(2, 2)], probe, spare_streams=[source(3, 3)],
        progress_callback=progress, provider_wait_timeout=0.05,
    )
    assert order == ['SKIPPED_PROVIDER_LIMIT', 'spare']
    assert {r['stream_id']: r['status'] for r in results} == {1: 'OK', 2: 'SKIPPED_PROVIDER_LIMIT', 3: 'OK'}


def test_no_second_wave_on_account_when_global_slots_are_released(scheduler):
    scheduler.global_limit = 2
    done = threading.Event()
    calls = []

    def probe(stream_id, **_):
        calls.append(stream_id)
        if stream_id == 1:
            assert done.wait(2)
        elif stream_id == 4:
            done.set()
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2), source(3, 2), source(4, 3)],
    )
    assert calls == [1, 2, 4]
    assert {r['stream_id']: r['status'] for r in rows} == {1: 'OK', 2: 'OK', 4: 'OK'}


def test_blocked_spare_never_waits_and_does_not_consume_the_primary_timeout(scheduler, monkeypatch):
    attempted = []
    released = Mock()
    deferred = Mock()
    next_started = threading.Event()
    limiter = scheduler.account_limiter
    reserve = limiter.reserve_profile_for_stream_with_url

    def reserve_if_free(stream):
        attempted.append(stream['id'])
        if stream['id'] == 2:
            return False, 'active_viewers', None, None
        return reserve(stream)

    monkeypatch.setattr(limiter, 'reserve_profile_for_stream_with_url', reserve_if_free)
    retry = Mock(return_value=False)
    monkeypatch.setattr('apps.stream.probe_admission.ProbeAdmission.wait_for_retry', retry)
    limiter.udi_manager.viewers[40] = 1

    def probe(stream_id, **_):
        if stream_id == 1:
            assert next_started.wait(2)
        else:
            next_started.set()
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(4, 4), source(2, 2), source(3, 3)],
        provider_wait_timeout=300, defer_callback=deferred, spare_release_callback=released,
    )
    assert attempted == [1, 2, 3]
    assert {r['stream_id']: r['status'] for r in rows} == {1: 'OK', 3: 'OK'}
    deferred.assert_not_called()
    released.assert_not_called()
    retry.assert_not_called()


@pytest.mark.parametrize('outcome, confirmed', [
    ({'status': 'OK'}, True),
    ({'status': 'Timeout'}, True),
    ({'status': 'blank'}, True),
    ({'status': 'freeze'}, True),
    ({'status': 'Error', 'elapsed_time': 0.02}, True),
    ({'resolution': '1920x1080', 'fps': 25, 'bitrate_kbps': 1450}, True),
    ({'status': 'Error', 'elapsed_time': 0}, False),
    ({'status': 'ERROR', 'quality_reason': 'offline'}, False),
    ({'status': 'SKIPPED_PROVIDER_LIMIT', 'provider_limit_skipped': True}, False),
    ({'status': 'OK', 'cached': True}, False),
    ({'status': 'OK', 'from_cache': True}, False),
    ({'status': 'OK', 'stream_id': 999}, False),
    ({'status': 'PREEMPTED', 'preempted': True}, False),
    ({}, False),
    (None, False),
    (RuntimeError('worker failure'), False),
])
def test_only_confirmed_spare_results_are_published(scheduler, outcome, confirmed):
    finished = threading.Event()
    progress = []
    starts = []
    releases = []

    def probe(stream_id, **_):
        if stream_id == 1:
            assert finished.wait(2)
            return success(1)
        finished.set()
        if isinstance(outcome, Exception):
            raise outcome
        return {'stream_id': stream_id, **outcome} if outcome is not None else None

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2)],
        start_callback=lambda stream, profile: starts.append(stream['id']),
        progress_callback=lambda n, total, row: progress.append(row['stream_id']),
        spare_release_callback=lambda stream: releases.append(stream['id']),
    )
    expected = [1, 2] if confirmed else [1]
    assert starts == [1, 2]
    assert sorted(progress) == expected
    assert sorted(r['stream_id'] for r in rows) == expected
    assert releases == ([] if confirmed else [2])


@pytest.mark.parametrize('event', ['recheck', 'pause', 'abort', 'viewer'])
def test_an_active_spare_yields_to_recheck_pause_abort_or_viewer_without_retry(scheduler, event):
    scheduler.global_limit = 2
    limiter = scheduler.account_limiter
    abort = threading.Event()
    recheck = threading.Event()
    started = threading.Event()
    primary_done = threading.Event()
    calls = []
    checks = []
    releases = []

    def probe(stream_id, stream_url, preempt_check, **_):
        calls.append(stream_id)
        if stream_id == 1:
            assert started.wait(2)
            return success(1)
        checks.append(preempt_check())
        started.set()
        assert primary_done.wait(2)
        if event == 'viewer':
            limiter.udi_manager.viewers[int(stream_url.split('profile=')[1])] = 1
        checks.append(preempt_check())
        if event == 'pause':
            recheck.clear()
        # A late OK from a noncooperative worker must not be published either.
        return success(stream_id)

    def progress(done, total, row):
        if row['stream_id'] == 1:
            if event == 'abort':
                abort.set()
            elif event in ('recheck', 'pause'):
                recheck.set()
            primary_done.set()

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2), source(3, 3)],
        abort_event=abort, spare_cancel=SimpleNamespace(is_set=recheck.is_set),
        progress_callback=progress, spare_release_callback=lambda stream: releases.append(stream['id']),
    )
    assert calls == [1, 2]
    assert checks == [False, True]
    assert releases == [2]
    assert [(r['stream_id'], r['status']) for r in rows] == [(1, 'OK')]


def test_pause_between_reservation_and_start_releases_tracker_and_all_capacity(scheduler):
    paused = threading.Event()
    calls = []
    released = Mock()

    def publish_start(stream, profile):
        if stream['id'] == 2:
            paused.set()

    def probe(stream_id, **_):
        calls.append(stream_id)
        assert paused.wait(2)
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2), source(3, 3)],
        start_callback=publish_start, spare_cancel=SimpleNamespace(is_set=paused.is_set),
        spare_release_callback=released,
    )
    assert calls == [1]
    assert [r['stream_id'] for r in rows] == [1]
    released.assert_called_once_with(source(2, 2))


def test_stagger_is_interrupted_when_primary_finishes(scheduler, monkeypatch):
    # Never sleep once for each pending candidate after primary work finishes.
    sleep = Mock()
    monkeypatch.setattr('apps.stream.concurrent_stream_limiter.time.sleep', sleep)
    calls = []

    def probe(stream_id, **_):
        calls.append(stream_id)
        threading.Event().wait(0.01)
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2), source(3, 3), source(4, 4)],
        stagger_delay=30,
    )
    assert calls == [1]
    assert [r['stream_id'] for r in rows] == [1]
    sleep.assert_not_called()


def test_only_the_shared_semaphore_can_authorize_a_spare(scheduler):
    primary = threading.Event()
    denied = threading.Event()
    slots = threading.BoundedSemaphore(1)

    def acquire(*, blocking):
        if slots.acquire(blocking=blocking):
            primary.set()
            return True
        denied.set()
        return False

    def probe(stream_id, **_):
        assert denied.wait(2)
        return success(stream_id)

    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], probe, spare_streams=[source(2, 2)],
        probe_slots=SimpleNamespace(acquire=acquire, release=slots.release),
    )
    assert primary.is_set() and denied.is_set() and slots.acquire(blocking=False)
    assert [(r['stream_id'], r['status']) for r in rows] == [(1, 'OK')]


def test_last_primary_can_finish_while_a_spare_reservation_is_being_checked(scheduler, monkeypatch):
    reserving = threading.Event()
    primary_finished = threading.Event()
    limiter = scheduler.account_limiter
    available = limiter.get_available_slots
    finish = ProbeAdmission.finish
    starts = []

    def hint(account):
        reserving.set()
        assert primary_finished.wait(2)
        return available(account)

    def measure(stream_id, **_):
        assert reserving.wait(2)
        return success(stream_id)

    def on_finish(timing, account):
        if account == 1:
            primary_finished.set()
        return finish(timing, account)

    monkeypatch.setattr(limiter, 'get_available_slots', hint)
    monkeypatch.setattr(ProbeAdmission, 'finish', on_finish)
    rows = scheduler.check_streams_with_limits(
        [source(1, 1)], measure, spare_streams=[source(2, 2)],
        start_callback=lambda stream, profile: starts.append(stream['id']),
    )
    assert reserving.is_set() and primary_finished.is_set()
    assert starts == [1]
    assert [(r['stream_id'], r['status']) for r in rows] == [(1, 'OK')]
