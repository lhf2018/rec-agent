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

# Optional dashboard-only scenarios. This module always requires an isolated DB;
# production endpoints never accept a fake clock or fake weather request.
scenario = os.environ.get('REC_AGENT_ACCEPTANCE_SCENARIO', '')
if scenario:
    from rec_agent.proactive import ProactiveService
    from rec_agent.timeutil import utc_now, to_utc_iso
    class AcceptanceWeather:
        def current(self, lng, lat, *, enabled=True, now=None):
            if not enabled or scenario == 'weather-offline':
                return {'available': False, 'label': '天气暂不可用', 'reason': 'acceptance_offline'}
            return {'available': True, 'temperature_c': 9, 'precipitation_mm': 1.2,
                    'weather_code': 61, 'label': '降雨（验收模拟）', 'source': 'acceptance_fixture',
                    'observed_at': to_utc_iso(now), 'cached': False}
    class AcceptanceProactive(ProactiveService):
        def __init__(self, service):
            super().__init__(service, AcceptanceWeather(), clock=lambda: utc_now().replace(hour=4, minute=10))
    api.ProactiveService = AcceptanceProactive
