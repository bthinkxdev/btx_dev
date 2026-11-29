"""Tiny client for a free, OpenAI-compatible chat-completions API (default: Groq free tier).

Used by the website chatbot and the CRM sales analyst. Raises `LLMUnavailable` for anything that
should make the caller fall back to its built-in (non-AI) answer: no key, quota used up, timeout,
or provider error. A per-day call counter keeps usage inside the free quota.
"""
from __future__ import annotations

import logging

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger('crm.llm')


class LLMUnavailable(Exception):
    pass


class LLMBusy(LLMUnavailable):
    """The provider asked for a pause ("too many requests") of `wait` seconds."""

    def __init__(self, wait: float, message: str):
        super().__init__(message)
        self.wait = wait


class LLMGarbled(LLMUnavailable):
    """The model answered, but not in a usable form. Asking again usually works."""


def configured() -> bool:
    return bool(settings.CHATBOT_API_KEY)


def _take_daily_slot() -> bool:
    key = f'llm-calls:{timezone.localdate().isoformat()}'
    try:
        cache.add(key, 0, 60 * 60 * 26)
        return cache.incr(key) <= settings.CHATBOT_DAILY_AI_LIMIT
    except Exception:  # cache trouble must not take the chat down
        return True


def complete(messages: list[dict], *, max_tokens: int = 450, temperature: float = 0.4, timeout: int = 20) -> tuple[str, str]:
    """Return (text, model_used) or raise LLMUnavailable."""
    if not configured():
        raise LLMUnavailable('no API key')
    if not _take_daily_slot():
        raise LLMUnavailable('daily AI limit reached')
    models = [settings.CHATBOT_MODEL]
    if settings.CHATBOT_FALLBACK_MODEL and settings.CHATBOT_FALLBACK_MODEL != settings.CHATBOT_MODEL:
        models.append(settings.CHATBOT_FALLBACK_MODEL)
    last = 'unknown'
    for model in models:
        try:
            r = requests.post(
                f'{settings.CHATBOT_BASE_URL}/chat/completions',
                headers={'Authorization': f'Bearer {settings.CHATBOT_API_KEY}', 'Content-Type': 'application/json'},
                json={'model': model, 'messages': messages, 'max_tokens': max_tokens, 'temperature': temperature},
                timeout=timeout)
        except requests.RequestException as exc:
            last = f'{model}: {exc.__class__.__name__}'
            logger.warning('LLM request failed (%s)', last)
            continue
        if r.status_code == 200:
            try:
                text = (r.json()['choices'][0]['message']['content'] or '').strip()
            except (KeyError, IndexError, ValueError):
                last = f'{model}: bad response'
                continue
            if text:
                return text, model
            last = f'{model}: empty'
            continue
        last = f'{model}: HTTP {r.status_code}'
        logger.warning('LLM error %s %s', r.status_code, r.text[:200])
        if r.status_code in (401, 403):   # bad key: the other model will not help
            break
    raise LLMUnavailable(last)


def tool_models() -> list[str]:
    """The configured model, then the fallback."""
    return list(dict.fromkeys(m for m in (settings.CHATBOT_MODEL, settings.CHATBOT_FALLBACK_MODEL) if m))


def converse(messages: list[dict], tools: list[dict], *, model: str, max_tokens: int = 1000, temperature: float = 0.2,
             timeout: int = 20) -> dict:
    """One turn of a chat in which the model may ask for tools. Returns the assistant message.

    It tries once and never sleeps, so the web request that called it stays short: the caller decides whether to pause,
    try the other model or give up."""
    if not configured():
        raise LLMUnavailable('no API key')
    if not _take_daily_slot():
        raise LLMUnavailable('daily AI limit reached')
    try:
        r = requests.post(
            f'{settings.CHATBOT_BASE_URL}/chat/completions',
            headers={'Authorization': f'Bearer {settings.CHATBOT_API_KEY}', 'Content-Type': 'application/json'},
            json={'model': model, 'messages': messages, 'tools': tools, 'tool_choice': 'auto',
                  'max_tokens': max_tokens, 'temperature': temperature},
            timeout=timeout)
    except requests.RequestException as exc:
        logger.warning('LLM request failed (%s: %s)', model, exc.__class__.__name__)
        raise LLMUnavailable(f'{model}: {exc.__class__.__name__}') from exc
    if r.status_code == 200:
        try:
            message = r.json()['choices'][0]['message']
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMUnavailable(f'{model}: bad response') from exc
        if message.get('content') or message.get('tool_calls'):
            return message
        raise LLMGarbled(f'{model}: empty')
    logger.warning('LLM error %s %s', r.status_code, r.text[:200])
    if r.status_code == 429:
        try:
            wait = float(r.headers.get('retry-after', ''))
        except ValueError:
            wait = 20.0
        raise LLMBusy(wait, f'{model}: too many requests')
    if r.status_code == 400 and ('tool_use_failed' in r.text or 'Tool call validation failed' in r.text):
        raise LLMGarbled(f'{model}: malformed tool call')
    raise LLMUnavailable(f'{model}: HTTP {r.status_code}')
