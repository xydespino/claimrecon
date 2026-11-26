"""Model provider layer.

Two providers share one interface, so the pipeline code doesn't care which runs:

  AnthropicProvider  calls the Claude Messages API over HTTPS (no SDK needed).
                     Set ANTHROPIC_API_KEY; optionally CLAIMRECON_MODEL.
  OfflineProvider    deterministic heuristics that read the SAME redacted prompt.
                     Used for tests, CI, and as the baseline the LLM is compared to.

Pick one with CLAIMRECON_PROVIDER=anthropic|offline (default: anthropic if a key
is set, otherwise offline).

Every call is logged to the llm_calls table with the redacted prompt, the raw
response, latency and token counts. Unredacted text is never logged.
"""

import json
import os
import re
import time
import urllib.request

DEFAULT_MODEL = "claude-haiku-5-5"
API_URL = "https://api.anthropic.com/v1/messages"


class ProviderError(RuntimeError):
    pass


def _extract_json(text: str):
    """Pull the first JSON object out of a model reply, tolerating ``` fences."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ProviderError("no JSON object in model reply")
    return json.loads(m.group(0))


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, model: str = None, api_key: str = None, max_tokens: int = 4000):
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise ProviderError("ANTHROPIC_API_KEY not set")
        self.model = model or os.environ.get("CLAIMRECON_MODEL", DEFAULT_MODEL)
        self.max_tokens = max_tokens

    def complete_json(self, task: str, system: str, prompt: str) -> tuple:
        body = json.dumps({
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": 0,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = urllib.request.Request(API_URL, data=body, method="POST", headers={
            "content-type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        })
        last_err = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = json.loads(resp.read())
                text = "".join(b.get("text", "") for b in data.get("content", []))
                usage = data.get("usage", {})
                return _extract_json(text), text, usage.get("input_tokens"), usage.get("output_tokens")
            except (urllib.error.URLError, ProviderError, json.JSONDecodeError) as e:
                last_err = e
                time.sleep(2 ** attempt)
        raise ProviderError(f"model call failed after retries: {last_err}")


class OfflineProvider:
    """Heuristic stand-in. Reads the same redacted prompt the LLM would."""
    name = "offline"
    model = "heuristic-v1"

    def complete_json(self, task: str, system: str, prompt: str) -> tuple:
        from claimrecon import offline
        if task == "EXTRACT":
            out = offline.extract(prompt)
        elif task == "TRIAGE":
            out = offline.triage(prompt)
        else:
            raise ProviderError(f"unknown task {task}")
        return out, json.dumps(out), None, None


def get_provider():
    choice = os.environ.get("CLAIMRECON_PROVIDER")
    if choice == "offline" or (choice is None and not os.environ.get("ANTHROPIC_API_KEY")):
        return OfflineProvider()
    return AnthropicProvider()


def call_logged(con, provider, task: str, subject: str, system: str, prompt: str):
    """Call the provider and write an audit row. Returns parsed JSON or raises."""
    t0 = time.time()
    try:
        parsed, raw, tin, tout = provider.complete_json(task, system, prompt)
        ok, err = 1, None
    except Exception as e:  # logged, then re-raised
        parsed, raw, tin, tout, ok, err = None, str(e), None, None, 0, e
    con.execute("""INSERT INTO llm_calls (task, provider, model, subject_ref, prompt_redacted, response,
                   ok, latency_ms, input_tokens, output_tokens) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (task, provider.name, provider.model, subject, prompt, raw, ok,
                 int((time.time() - t0) * 1000), tin, tout))
    if err:
        raise err
    return parsed
