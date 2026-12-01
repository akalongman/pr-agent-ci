Draft only, not posted to The-PR-Agent/pr-agent.

Title: Fall back to a second key of the same provider when the first key's budget is exhausted

### Feature request

[`retry_with_fallback_models`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/algo/pr_processing.py#L963-L1016) walks `(model, deployment)` pairs from `config.fallback_models` and `openai.fallback_deployments`, but never another key: the handler [captures one key per provider when it is built](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/algo/ai_handlers/litellm_ai_handler.py#L551-L556) (`anthropic.key` or `ANTHROPIC_API_KEY`) and sends it as `api_key` with every call. When that key's organization is out of budget, every fallback model of the same provider fails the same way, and the loop gives up with "Failed to generate prediction with any model of [...]".

I know where you stand before v1. On #3640 you wrote "before v1 we are taking bug fixes and work aligned with what exists (#3147)", and the 8 November status on #3147 keeps "no new model calls, only optimising what we have". So I am asking before writing anything. I think this fits: it extends your fallback chain, is off unless a host configures a second key, and with the switch in (b) below adds no model call except on an exhausted budget. There it sends the failed call again with the next key, where today the chain moves on to the next fallback model, which for the same provider uses the same exhausted key. If you would rather keep it until v1, I will wait.

The proposal is a host-only list of further keys per provider, tried in order. Two questions of shape:

1. **When to switch.** (a) Walk the whole chain once per key: no new error classification, but the next key reruns the chain after any failure, an outage or a timeout included, spending the second organization's budget on failures no key can fix. (b) Switch to the next key, and stay on it for the rest of the run, only on an answer that means the account is out of budget (for Anthropic, a 400 naming the spend limit, or a 429 whose `error_code` is `enforced_spend_limit_reached`). It reads provider error bodies, so a reworded message means no switch and the run fails as today. I lean to (b), the rule the AWS fallback follows since #4414: with `AWS_USE_IMDS` the handler moves to the static AWS credentials, and stays on them, only when the ambient ones fail (an authentication or permission error, or a failed refresh), no longer on a 503 or a timeout (#4413).
2. **How the key reaches the call.** The loop swaps deployments by setting `openai.deployment_id`, which the handler reads on each call. Keys are captured in `__init__`, so each attempt would carry a key index that `_get_provider_request_params` resolves, rather than writing a key into settings. Does that fit where you want the handler to go?

The keys stay host-only in the sense of #3147. `anthropic.key` is protected by the suffix rule in [`is_repo_host_only_key`](https://github.com/The-PR-Agent/pr-agent/blob/e34269a5faca6de7c5ef29b0a8eee417ee3019d0/pr_agent/config_security.py#L162-L175), which repository settings and comment arguments both apply. A name like `anthropic.fallback_keys` ends in `keys` and would slip past it, so it would get its own entry in `REPO_HOST_ONLY_KEYS_BY_SECTION`, with tests for both paths. It would be read like `anthropic.key`, from the host's `.secrets.toml` or environment.

If you want it, I will send the pull request, for Anthropic first or for every provider in `PROVIDER_SETTING_PATHS`, as you prefer.

### Motivation

We run pr-agent in CI as a merge request reviewer on Claude models, with the fallback model on Anthropic too, so the code goes to one provider. Anthropic's monthly spend cap, and a spend limit set on the organization, apply to every key in it, so only another organization's key gets past them. Our budget ran out twice in November. A fallback model from another provider would send the code to a second vendor and change the reviewer.

Today I carry a step outside pr-agent that probes the primary key with a one-token request before each run and exports the next organization's key on a budget stop. It costs a request per run, decides only before the run starts, and recognises each budget answer by its status and message. Inside the fallback chain the switch would happen on the real call, only when needed, and that step could go.
