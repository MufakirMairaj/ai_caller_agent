import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.knowledge_base import KnowledgeBase  # noqa: E402
from app.order_store import OrderStore  # noqa: E402
from app.state import CallContext  # noqa: E402
from app.tools import ToolBox  # noqa: E402
from scripts.make_sample_products import write_products  # noqa: E402


@pytest.fixture
def products_path(tmp_path):
    return write_products(tmp_path / "products.xlsx", force=True)


@pytest.fixture
def kb(products_path):
    return KnowledgeBase(products_path)


@pytest.fixture
def store(tmp_path):
    return OrderStore(tmp_path / "orders.xlsx", tmp_path / "orders_pending.csv", "Asia/Karachi", retries=2, retry_delay=0.01)


@pytest.fixture
def ctx():
    return CallContext()


@pytest.fixture
def toolbox(kb, store, ctx):
    return ToolBox(kb, store, ctx, "PKR")
