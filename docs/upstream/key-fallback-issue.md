Draft only, not posted to The-PR-Agent/pr-agent.

Title: Fall back to a second key of the same provider when the first key's budget is exhausted

### Feature request

[`retry_with_fallback_models`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/algo/pr_processing.py#L963-L1016) walks `(model, deployment)` pairs from `config.fallback_models` and `openai.fallback_deployments`, but never another key: the handler [captures one key per provider when it is built](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/algo/ai_handlers/litellm_ai_handler.py#L551-L556) (`anthropic.key` or `ANTHROPIC_API_KEY`) and sends it as `api_key` with every call. When that key's organization is out of budget, every fallback model of the same provider fails the same way, and the loop gives up with "Failed to generate prediction with any model of [...]".

I would like to add a host-only list of further keys per provider, tried in order once the configured key is out of budget. Before any code: do you want this at all, and in which shape?

1. **How the chain walks the keys.** (a) The whole chain once per key: everything on the configured key first, as today, then the same chain on the next key. No new error classification, but the exhausted key still takes its calls, and a spend-cap 429 (no `retry-after`) gets the `num_retries` backoff on each model first. (b) The next key before the next model, only on an error that means the account is out. Fewer calls, but it reads provider error bodies (for Anthropic, a 400 naming the spend limit, or a 429 whose `error_code` is `enforced_spend_limit_reached`). I lean to (a).
2. **How the key reaches the call.** The loop swaps deployments by setting `openai.deployment_id`, which the handler reads on each call. Keys are captured in `__init__`, so each attempt would carry a key index that `_get_provider_request_params` resolves, rather than writing a key into settings. Does that fit where you want the handler to go?

The keys stay host-only in the sense of #3147. `anthropic.key` is protected by the suffix rule in [`is_repo_host_only_key`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/config_security.py#L162-L175), which repository settings and comment arguments both apply. A name like `anthropic.fallback_keys` ends in `keys` and would slip past it, so it would get its own entry in `REPO_HOST_ONLY_KEYS_BY_SECTION`, with tests for both paths. It would be read like `anthropic.key`, from the host's `.secrets.toml` or environment.

There is a precedent: with `AWS_USE_IMDS`, an AWS call refused with an authentication or permission error is sent again with the static AWS credentials. This applies the same idea to budgets, inside the existing chain.

If you want it, I will send the pull request: off unless a host configures a second key, for Anthropic first or for every provider in `PROVIDER_SETTING_PATHS`, as you prefer.

### Motivation

We run pr-agent in CI as a merge request reviewer on Claude models, with the fallback model on Anthropic too, so the code goes to one provider. Anthropic applies spend limits to the organization or to a workspace in it, so every key there stops together, and only another organization's key gets past it. Our budget ran out twice in November. A fallback model from another provider would send the code to a second vendor and change the reviewer.

Today I carry a step outside pr-agent that probes the primary key with a one-token request before each run and exports the next organization's key on a budget stop. It costs a request per run, decides only before the run starts, and recognises each budget answer by its status and message. Inside the fallback chain the switch would happen on the real call, only when needed, and that step could go.
