"""Isolated acceptance server; never points at the default personal database."""
import os
from pathlib import Path

import rec_agent.api as api
from rec_agent.catalog import Catalog
from rec_agent.config import Settings
from rec_agent.models import UserSnapshot
from rec_agent.service import RecommendationService
from rec_agent.store import Store

catalog = Catalog()
catalog.users['u_learning_demo'] = UserSnapshot(user_id='u_learning_demo', tenant_id='t_demo', city='上海')
api.service = RecommendationService(catalog, Store(Path(os.environ['REC_AGENT_ACCEPTANCE_DB'])),
                                    Settings(use_mock_llm=True))
app = api.app
