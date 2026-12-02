from src.hub_store import HubStore


def test_pending_runtime_preserves_ai_completion_and_newer_sample(tmp_path):
    store=HubStore(str(tmp_path))
    store.record_runtime('p','online',last_ai_at=1000,at_ms=1000)
    sent=store.runtime_pending()
    store.record_runtime('p','error','ai_error',at_ms=2000)
    store.runtime_ack(sent)
    current=store.runtime_pending()
    assert len(current)==1 and current[0]['run_status']=='error'
    assert current[0]['last_ai_at']==1000
    store.record_runtime('p','online',last_ai_at=500,at_ms=500)
    assert store.runtime_pending()[0]['at_ms']==2000
    store.close()
    store=HubStore(str(tmp_path))
    assert store.runtime_pending()[0]['last_ai_at']==1000
    store.runtime_ack(store.runtime_pending())
    assert store.runtime_pending()==[]
    store.close()


def test_failed_runtime_delivery_keeps_sample_and_does_not_block_events(tmp_path):
    from tests.test_hub_mode import _runtime
    from src.hub_client import HubError
    runtime,client=_runtime(tmp_path)
    runtime.record_runtime('recP','online',last_ai_at=1000)
    def unavailable(items):
        raise HubError(404,'404','old server')
    client.points_runtime=unavailable
    runtime.flush()
    assert len(runtime.store.runtime_pending())==1
    runtime._runtime_retry_after=0
    received=[]
    client.points_runtime=lambda items:received.extend(items)
    runtime.flush()
    assert received[0]['last_ai_at']==1000
    assert runtime.store.runtime_pending()==[]
    runtime.store.close()


def test_heartbeat_and_ai_time_are_independent(tmp_path):
    store=HubStore(str(tmp_path))
    store.record_runtime('p','checking',heartbeat_at=1000,at_ms=1000)
    store.record_runtime('p','online',last_ai_at=2000,at_ms=2000)
    row=store.runtime_pending()[0]
    assert row['heartbeat_at']==1000 and row['last_ai_at']==2000
    store.record_runtime('p','checking',heartbeat_at=3000,at_ms=3000)
    store.record_runtime('p','error','capture_error',at_ms=4000)
    row=store.runtime_pending()[0]
    assert row['heartbeat_at']==3000 and row['last_ai_at']==2000
    store.close()
