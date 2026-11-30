// The provider and model-name parity cases, for names.test.ts.
//
// A mod test runs with no filesystem, so it cannot read
// .claude/statusline/fixtures/model_names.json. This file carries the same
// cases as a JSON literal; tests/test_plugin_agent_rows.py parses the literal
// and asserts it equals the fixture, and feeds the fixture to statusline.py.
// Change the fixture and this file together.
//
// Tokens are fake (`ccr-test`, `not-ccr`): only the `ccr-` prefix matters.

export type ModelNameCase = {
  base_url: string | null
  token: string | null
  model: string
  provider: string
  label: string
}

export const MODEL_NAME_CASES: readonly ModelNameCase[] = [
  {
    "base_url": "https://claude-router.h02.activecdn.net",
    "token": null,
    "model": "zai-glm-5.3[1m]",
    "provider": "ccr",
    "label": "GLM-5.3"
  },
  {
    "base_url": "http://claude-router.localhost",
    "token": null,
    "model": "zai-glm-5.3-flash[1m]",
    "provider": "ccr",
    "label": "GLM-5.3-flash"
  },
  {
    "base_url": "http://127.0.0.1:3456",
    "token": "ccr-test",
    "model": "ocg-deepseek-v4-flash-haiku",
    "provider": "ccr",
    "label": "DeepSeek"
  },
  {
    "base_url": null,
    "token": "ccr-test",
    "model": "claude-opus-5",
    "provider": "ccr",
    "label": "Opus"
  },
  {
    "base_url": "http://127.0.0.1:18083",
    "token": null,
    "model": "gemma",
    "provider": "local",
    "label": "Gemma local"
  },
  {
    "base_url": "https://api.z.ai/api/anthropic",
    "token": "not-ccr",
    "model": "glm-4.7",
    "provider": "zai",
    "label": "GLM-4.7"
  },
  {
    "base_url": "https://api.z.ai.unreachable.test/api/anthropic",
    "token": "not-ccr",
    "model": "glm-4.7",
    "provider": "zai",
    "label": "GLM-4.7"
  },
  {
    "base_url": null,
    "token": null,
    "model": "claude-opus-5",
    "provider": "claude",
    "label": "Opus"
  },
  {
    "base_url": null,
    "token": null,
    "model": "claude-opus-4-7[1m]",
    "provider": "claude",
    "label": "Opus"
  },
  {
    "base_url": null,
    "token": null,
    "model": "claude-sonnet-5",
    "provider": "claude",
    "label": "Sonnet"
  },
  {
    "base_url": null,
    "token": null,
    "model": "claude-haiku-4-5",
    "provider": "claude",
    "label": "Haiku"
  },
  {
    "base_url": null,
    "token": null,
    "model": "glm-4.7",
    "provider": "claude",
    "label": "GLM-4.7"
  },
  {
    "base_url": null,
    "token": null,
    "model": "some-new-model",
    "provider": "claude",
    "label": "some-new-model"
  },
  {
    "base_url": "http://192.168.1.20:8080",
    "token": null,
    "model": "qwen3-coder:30b",
    "provider": "local",
    "label": "Qwen3coder30b local"
  },
  {
    "base_url": "http://10.0.0.5:11434",
    "token": "not-ccr",
    "model": "llama-3.1-local",
    "provider": "local",
    "label": "llama-3.1-local"
  },
  {
    "base_url": "http://172.20.0.2:8000/v1",
    "token": null,
    "model": "Mistral Small",
    "provider": "local",
    "label": "Mistral local"
  },
  {
    "base_url": "https://open.bigmodel.cn/api/anthropic",
    "token": "not-ccr",
    "model": "GLM-5.1",
    "provider": "zai",
    "label": "GLM-5.1"
  },
  {
    "base_url": "https://dev.bigmodel.cn/api/anthropic",
    "token": "not-ccr",
    "model": "glm-4.5-air",
    "provider": "zai",
    "label": "GLM-4.5-air"
  },
  {
    "base_url": "https://api.deepseek.com/anthropic",
    "token": "not-ccr",
    "model": "deepseek-v4-pro",
    "provider": "deepseek",
    "label": "DeepSeek"
  },
  {
    "base_url": "https://api.fireworks.ai/inference",
    "token": "not-ccr",
    "model": "glm-5.1",
    "provider": "fireworks",
    "label": "Fireworks GLM-5.1"
  },
  {
    "base_url": "https://api.minimax.io/anthropic",
    "token": "not-ccr",
    "model": "MiniMax-M2.7",
    "provider": "minimax",
    "label": "MiniMax"
  },
  {
    "base_url": "https://api.moonshot.ai/anthropic",
    "token": "not-ccr",
    "model": "kimi-k2.5",
    "provider": "kimi",
    "label": "Kimi"
  },
  {
    "base_url": "https://gateway.example.com/anthropic",
    "token": "not-ccr",
    "model": "custom-model[200k]",
    "provider": "unknown",
    "label": "custom-model"
  },
  {
    "base_url": "HTTPS://CLAUDE-ROUTER.EXAMPLE.COM",
    "token": null,
    "model": "ZAI-glm-5.3",
    "provider": "ccr",
    "label": "GLM-5.3"
  }
]
