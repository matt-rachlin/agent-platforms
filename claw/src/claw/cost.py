"""Cost computation for LLM API calls."""

# (input_rate, output_rate) per million tokens in USD
MODEL_PRICING: dict[str, tuple[float, float]] = {
    # Local models — free
    "llama3.2": (0.0, 0.0),
    "llama3.1": (0.0, 0.0),
    "llama3": (0.0, 0.0),
    "mistral": (0.0, 0.0),
    "mixtral": (0.0, 0.0),
    "phi3": (0.0, 0.0),
    "phi4": (0.0, 0.0),
    "qwen2.5": (0.0, 0.0),
    "qwen2.5-coder": (0.0, 0.0),
    "gemma2": (0.0, 0.0),
    "gemma3": (0.0, 0.0),
    "deepseek-r1": (0.0, 0.0),
    "deepseek-v3": (0.0, 0.0),
    "codellama": (0.0, 0.0),
    "nomic-embed-text": (0.0, 0.0),
    # Kimi (Moonshot AI) — cloud routed via Ollama proxy
    "kimi-k2": (0.14, 0.28),
    "kimi-k2.5": (0.14, 0.28),
    "kimi-k2.5:cloud": (0.14, 0.28),
    # GLM (Zhipu AI)
    "glm-4": (0.07, 0.07),
    "glm-5": (0.07, 0.07),
    "glm-5:cloud": (0.07, 0.07),
    # Anthropic Claude
    "claude-opus-4": (15.0, 75.0),
    "claude-opus-4-5": (15.0, 75.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-4": (0.80, 4.0),
    "claude-haiku-4-5": (0.80, 4.0),
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-3-5-haiku": (0.80, 4.0),
    "claude-3-opus": (15.0, 75.0),
    # OpenAI
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4-turbo": (10.0, 30.0),
    "gpt-4": (30.0, 60.0),
    "gpt-3.5-turbo": (0.50, 1.50),
    "o1": (15.0, 60.0),
    "o1-mini": (3.0, 12.0),
    "o3-mini": (1.10, 4.40),
    # Google
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-1.5-pro": (1.25, 5.0),
    "gemini-1.5-flash": (0.075, 0.30),
    # Mistral
    "mistral-large": (2.0, 6.0),
    "mistral-small": (0.10, 0.30),
    "codestral": (0.20, 0.60),
}

_FALLBACK_RATE = (0.0, 0.0)


def _lookup(model: str) -> tuple[float, float]:
    if model in MODEL_PRICING:
        return MODEL_PRICING[model]
    # Try prefix match (e.g. "llama3.2:8b" → "llama3.2")
    for key, rates in MODEL_PRICING.items():
        if model.startswith(key):
            return rates
    return _FALLBACK_RATE


def compute_cost(model: str, tokens: dict[str, int]) -> float:
    """Compute cost in USD for a model call.

    tokens dict expects keys: "input" and/or "output" (token counts).
    Returns 0.0 for unknown or local models.
    """
    input_rate, output_rate = _lookup(model)
    input_tokens = tokens.get("input", 0) or 0
    output_tokens = tokens.get("output", 0) or 0
    return (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000
