"""Explicit live-server entry point. Secrets are loaded by code, never printed."""
import argparse
import os
from pathlib import Path

from rec_agent.config import live_llm_settings
from rec_agent.secrets import DEFAULT_LLM_API_KEY_FILE, DEFAULT_LLM_CONFIG_FILE


def server_settings(key_file, config_file, *, base_url='', model=''):
    path = Path(key_file)
    if not path.is_file():
        raise ValueError('key_file_not_found')
    overrides = {'llm_api_key': '', 'llm_api_key_file': str(path),
                 'llm_config_file': str(config_file)}
    if base_url:
        overrides['llm_base_url'] = base_url
    if model:
        overrides['llm_model'] = model
    settings = live_llm_settings(**overrides)
    if not settings.llm_ready():
        raise ValueError('llm_not_configured')
    return settings


def main():
    parser = argparse.ArgumentParser(description='Start rec-agent with an external API key file.')
    parser.add_argument('--key-file', default=os.environ.get('REC_AGENT_LLM_API_KEY_FILE') or str(DEFAULT_LLM_API_KEY_FILE))
    parser.add_argument('--config-file', default=os.environ.get('REC_AGENT_LLM_CONFIG_FILE') or str(DEFAULT_LLM_CONFIG_FILE))
    parser.add_argument('--base-url', default='')
    parser.add_argument('--model', default='')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    try:
        settings = server_settings(args.key_file, args.config_file, base_url=args.base_url, model=args.model)
    except (ValueError, OSError):
        parser.exit(2, 'Cannot start live server: check external key file and provider configuration.\n')
    import uvicorn
    import rec_agent.api as api
    from rec_agent.service import RecommendationService

    api.service = RecommendationService(settings=settings)
    uvicorn.run(api.app, host=args.host, port=args.port)


if __name__ == '__main__':
    main()
