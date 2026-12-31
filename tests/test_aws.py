"""AWS deployment tests against moto (a local fake of S3, DynamoDB and SSM; no network, no AWS account).

The important one: a whole phone call where EVERY webhook is served by a different "Lambda instance"
(its own empty /tmp), sharing only the S3 bucket and the DynamoDB table - exactly what Lambda may do.
"""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("moto")
import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

import app.call_session as call_session_mod  # noqa: E402
import server  # noqa: E402
from app.cloud import DynamoCallStore, S3Sync, SyncConflict, load_ssm_secrets  # noqa: E402
from app.knowledge_base import KnowledgeBase  # noqa: E402
from app.order_store import Order, OrderLine, OrderStore  # noqa: E402
from scripts.make_sample_products import write_products  # noqa: E402
from tests.fakes import DELIVERY, FakeSender, Scripted, order_script, test_settings  # noqa: E402
from tests.test_server import client, post, says  # noqa: E402

BUCKET = "ai-caller-test-data"
TABLE = "ai-caller-test-calls"


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket=BUCKET)
        boto3.client("dynamodb").create_table(  # same layout as infra/terraform/dynamodb.tf
            TableName=TABLE, KeySchema=[{"AttributeName": "call_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "call_id", "AttributeType": "S"},
                                  {"AttributeName": "live", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": "live", "KeySchema": [{"AttributeName": "live", "KeyType": "HASH"}],
                                     "Projection": {"ProjectionType": "INCLUDE",
                                                    "NonKeyAttributes": ["caller", "info", "updated"]}}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _sync(d):
    return S3Sync(BUCKET, {d / "data": "data", d / "logs": "logs"})


def _order(name, phone, key):
    return Order(name, phone, [OrderLine("P001", "Samsung Galaxy A15 128GB", 1, 54999)], delivery_charge=0,
                 fulfilment="delivery", address_or_pickup_time="x", payment_method="cash on delivery",
                 idempotency_key=key)


def test_s3_sync_detects_conflicting_writes(aws, tmp_path):
    a, b = _sync(tmp_path / "a"), _sync(tmp_path / "b")
    pa, pb = tmp_path / "a/data/f.txt", tmp_path / "b/data/f.txt"
    pa.parent.mkdir(parents=True)
    pb.parent.mkdir(parents=True)
    pa.write_text("1")
    a.push(pa)
    assert b.pull(pb) and pb.read_text() == "1"
    assert not b.pull(pb)  # unchanged: 304, nothing downloaded
    pa.write_text("2")
    a.push(pa)
    pb.write_text("from b")
    with pytest.raises(SyncConflict):  # b's copy is stale: its write must not overwrite a's
        b.push(pb)
    assert b.pull(pb) and pb.read_text() == "2"
    assert a.key(pa) == "data/f.txt" and a.uri(pa) == f"s3://{BUCKET}/data/f.txt"


def test_orders_from_two_instances_at_once_are_all_kept(aws, tmp_path):
    stores = [OrderStore(tmp_path / f"i{i}/data/orders.xlsx", tmp_path / f"i{i}/data/orders_pending.csv",
                         sync=_sync(tmp_path / f"i{i}"), retry_delay=0.01) for i in range(2)]

    def save(i):
        return stores[i % 2].save_order(_order(f"Caller {i}", f"0300000000{i}", f"CA-{i}")).order_id

    with ThreadPoolExecutor(4) as ex:
        ids = list(ex.map(save, range(8)))
    assert len(set(ids)) == 8  # no order id given twice
    fresh = OrderStore(tmp_path / "c/data/orders.xlsx", tmp_path / "c/data/orders_pending.csv", sync=_sync(tmp_path / "c"))
    rows = fresh.read("orders")
    assert sorted(r["customer_name"] for r in rows) == sorted(f"Caller {i}" for i in range(8))


def test_stock_changes_from_two_instances_add_up(aws, tmp_path):
    seed = write_products(tmp_path / "seed/data/products.xlsx", force=True)
    _sync(tmp_path / "seed").push(seed)
    kbs = [KnowledgeBase(tmp_path / f"k{i}/data/products.xlsx", sync=_sync(tmp_path / f"k{i}")) for i in range(2)]
    start = kbs[0].get("P001").qty
    kbs[0].reserve_and_decrement([("P001", 2)])
    kbs[1].reserve_and_decrement([("P001", 3)])  # based on the same starting stock
    kbs[0].save()
    kbs[1].save()  # conflict -> re-download -> apply its own -3 on top of the other's -2
    check = KnowledgeBase(tmp_path / "k9/data/products.xlsx", sync=_sync(tmp_path / "k9"))
    assert check.get("P001").qty == start - 5


def test_dynamo_call_store_roundtrip_lock_and_active(aws):
    store = DynamoCallStore(TABLE)

    async def go():
        async with store.locked("CA1"):
            assert await store.get("CA1") is None
            await store.put("CA1", {"x": [1, 2, 3]}, active=True, caller="+923001112222", info={"step": "GREETING"})
        assert (await store.get("CA1"))["x"] == [1, 2, 3]
        assert [c["call_id"] for c in await store.active()] == ["CA1"]
        await store.put("CA1", {"x": []}, active=False)
        assert await store.active() == []

        order = []

        async def worker(name, hold):
            async with store.locked("CA2"):
                order.append(f"{name}-in")
                await asyncio.sleep(hold)
                order.append(f"{name}-out")

        await asyncio.gather(worker("a", 0.3), worker("b", 0))
        assert order[1].endswith("-out")  # never two webhooks of one call at the same time

    asyncio.run(go())


def test_ssm_secrets_are_loaded_into_env(aws, monkeypatch):
    ssm = boto3.client("ssm")
    ssm.put_parameter(Name="/ai-caller/test/OPENAI_API_KEY", Value="sk-from-ssm", Type="SecureString")
    ssm.put_parameter(Name="/ai-caller/test/TWILIO_AUTH_TOKEN", Value="tok", Type="SecureString")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    assert load_ssm_secrets("/ai-caller/test/") == 2
    assert os.environ["OPENAI_API_KEY"] == "sk-from-ssm" and os.environ["TWILIO_AUTH_TOKEN"] == "tok"


def test_whole_call_with_every_webhook_on_a_new_lambda_instance(aws, tmp_path, monkeypatch):
    seed = write_products(tmp_path / "seed/data/products.xlsx", force=True)
    _sync(tmp_path / "seed").push(seed)
    script = order_script("P085", 2, "Ali Khan", "03001234567", DELIVERY)

    def make(settings, system, toolbox):
        brain = Scripted(toolbox, [])
        brain.turns = script  # shared: each turn used once across instances
        return brain

    monkeypatch.setattr(call_session_mod, "make_provider", make)
    sent = FakeSender()
    n = 0

    def new_instance():
        nonlocal n
        n += 1
        d = tmp_path / f"lambda{n}"
        s = test_settings(d / "data", logs_dir=d / "logs", s3_bucket=BUCKET, calls_table=TABLE)
        p = server.Phone(s)
        p.notifier.sender = sent
        p.notifier._backoff = [0]
        monkeypatch.setattr(server, "_phone", p)
        return p

    async def go():
        out = []
        async with client() as c:
            new_instance()
            out.append(await post(c, "/twilio/voice", CallSid="CA-lambda", From="+923001234567"))
            for line in ["two usb c cables", "yes", "no thanks bye"]:
                new_instance()
                out.append(await post(c, "/twilio/gather", CallSid="CA-lambda", SpeechResult=line, Confidence="0.9"))
            new_instance()
            await post(c, "/twilio/status", CallSid="CA-lambda", CallStatus="completed")
        return out

    out = asyncio.run(go())
    assert "automated AI assistant" in says(out[0])
    assert any("order number is zero zero zero one" in says(x) for x in out)
    assert "<Hangup" in out[-1]
    check = new_instance()
    orders = check.store.read("orders")
    assert len(orders) == 1 and orders[0]["call_id"] == "CA-lambda" and orders[0]["order_total"] == 2 * 799 + 200
    call = check.store.read("calls")
    assert len(call) == 1 and call[0]["outcome"] == "order placed"
    assert call[0]["transcript_path"].startswith(f"s3://{BUCKET}/logs/call_")
    assert check.kb.get("P085").qty == KnowledgeBase(seed).get("P085").qty - 2  # stock saved to S3
    assert any("New order ORD-" in m["Subject"] for m in sent.sent)
