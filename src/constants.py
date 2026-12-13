"""Centralized constants for AI Dev Digest."""

import os

# Application info
APP_NAME = "AI Dev Digest"
APP_VERSION = "2.0.0"
USER_AGENT = f"{APP_NAME}/{APP_VERSION} (https://github.com/vickey-kapoor/ai-research-digest)"

# Network settings
REQUEST_TIMEOUT = 30  # seconds
MAX_RETRIES = 3

# Deduplication settings
DEDUP_SIMILARITY_THRESHOLD = float(os.getenv("DEDUP_SIMILARITY_THRESHOLD", "0.85"))

# Digest settings
DIGEST_MAX_RESULTS = int(os.getenv("DIGEST_MAX_RESULTS", "10"))

# OpenAI model settings
OPENAI_MODEL = "gpt-4o-mini"
OPENAI_TEMPERATURE = 0.7
OPENAI_TEMPERATURE_RANKING = 0.0
OPENAI_TEMPERATURE_SUMMARY = 0.2
OPENAI_MAX_TOKENS_RANKING = 250
OPENAI_MAX_TOKENS_SUMMARY = 500
OPENAI_MAX_TOKENS_DETAILED = 1500
OPENAI_MAX_TOKENS_BUNDLE = 1800

# Quality & grounding gates (fail closed when unmet)
MIN_GROUNDING_CHARS = int(os.getenv("MIN_GROUNDING_CHARS", "40"))
MIN_QUALITY_SCORE = float(os.getenv("MIN_QUALITY_SCORE", "5.0"))
MIN_LLM_RANK_SCORE = float(os.getenv("MIN_LLM_RANK_SCORE", "6.0"))

# Short/ambiguous acronyms matched case-sensitively with word boundaries
CASE_SENSITIVE_ACRONYMS = {
    "LoRA",
    "QLoRA",
    "RAG",
    "PEFT",
    "TPU",
    "CUDA",
    "MCP",
}

# Source credibility tier weights (0.0 - 1.0) used in deterministic quality gating
SOURCE_TIER_WEIGHTS = {
    "OpenAI": 1.0,
    "Anthropic": 1.0,
    "Google DeepMind": 1.0,
    "PyTorch": 0.95,
    "Hugging Face": 0.9,
    "Meta AI": 0.85,
    "GitHub": 0.8,
    "AWS AI": 0.55,
    "Hacker News": 0.45,
    "Microsoft AI": 0.7,
    "Google AI": 0.35,
}

# Telegram settings
TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

# Data cap settings
PAPERS_CAP = 500
DIGEST_CAP_DAYS = 90

# Thread pool settings
THREAD_POOL_WORKERS = 2

# Keywords for developer-facing computer use agent features
PRODUCT_FEATURE_KEYWORDS = [
    "computer use",
    "computer-use",
    "browser use",
    "browser-use",
    "WebArena",
    "webarena",
    "OSWorld",
    "osworld",
    "ScreenSpot",
    "screenspot",
    "WebVoyager",
    "webvoyager",
    "Mind2Web",
    "mind2web",
    "playwright",
    "puppeteer",
    "selenium",
    "click agent",
    "agentic browser",
    "screen grounding",
    "screen capture",
    "computer control",
    "GUI automation",
    "GUI agent",
    "web automation",
    "web browsing agent",
    "desktop agent",
]

# Simplified keywords for filtering (lowercase) — computer use agents only
FILTER_KEYWORDS = [
    "computer use",
    "computer-use",
    "browser use",
    "browser-use",
    "webarena",
    "osworld",
    "screenspot",
    "webvoyager",
    "mind2web",
    "playwright",
    "puppeteer",
    "selenium",
    "click agent",
    "agentic browser",
    "screen grounding",
    "screen capture",
    "computer control",
    "gui automation",
    "gui agent",
    "web automation",
    "web browsing agent",
    "desktop agent",
]

# Keywords to exclude non-developer content (word-boundary matched across sources)
EXCLUDE_KEYWORDS = [
    "partnership",
    "partners with",
    "policy",
    "regulation",
    "safety board",
    "advisory",
    "hiring",
    "careers",
    "joins",
    "leadership",
    "appointed",
    "raises",
    "funding round",
]

# Context-aware exclusion patterns (regex, applied with word boundaries)
# Title-only patterns avoid false exclusions when technical changelogs mention e.g. "scheduler policy"
TITLE_EXCLUDE_PATTERNS = [
    r"\bpartnership\b",
    r"\bpartners with\b",
    r"\bindustrial policy\b",
    r"\bpublic policy\b",
    r"\bpolicy\b",
    r"\bregulation\b",
    r"\bsafety board\b",
    r"\badvisory board\b",
    r"\bchild safety\b",
    r"\bcommunity safety\b",
    r"\bsafety fellowship\b",
    r"\bhiring\b",
    r"\bcareers\b",
    r"\bto join\b",
    r"\bjoins\b",
    r"\bleadership\b",
    r"\bappointed\b",
    r"\bacquires\b",
    r"\braises\s+\$?\d",
    r"\bfunding round\b",
    r"\bvaluation\b",
    r"\bbuilt a \$\d+[bm]\b",
    r"\bpricing for teams\b",
    r"\borganizing your space\b",
    r"\bvibe coding course\b",
    r"\bi cancelled\b",
    r"\bthoughts and feelings\b",
    r"\bfor marketing teams\b",
    r"\bfor customer success\b",
    r"\bfor creative work\b",
    r"\bserves ads\b",
    r"\bad placements?\b",
    r"\bage-verification\b",
    r"\bemail reputation\b",
    r"\bhelps\s+\w+\s+advance ai\b",
    r"\bautomates food distribution\b",
    r"\bemployee mouse movements\b",
    r"\bbilling issue\b",
    r"\block(?:ing)? people out\b",
    r"\bremoved\b.*\bplan\b",
    r"\bsilently removed\b",
    r"\berdos problem\b|\berdős problem\b",
    r"\bbill that would\b",
    r"\bselling chatgpt ad\b",
    r"\busing custom gpts\b",
    r"\busing projects in chatgpt\b",
    r"\bpersonalized title suggestions\b|\bpersonalised title suggestions\b",
    r"\bflexible pricing\b",
]

# Body-level exclusions are stricter to avoid dropping technical release notes (e.g. "scheduler policy")
BODY_EXCLUDE_PATTERNS = [
    r"\bpartnership\b",
    r"\bpartners with\b",
    r"\bfunding round\b",
    r"\bsafety board\b",
    r"\badvisory board\b",
    r"\bhiring\b",
    r"\bcareers\b",
    r"\bcommunity safety in chatgpt\b",
    r"\bindustrial policy\b",
    r"\bpublic policy\b",
]

# Blog RSS feeds for AI labs and platforms
BLOG_FEEDS = {
    "OpenAI": "https://openai.com/blog/rss.xml",
    "Google DeepMind": "https://deepmind.google/blog/rss.xml",
    "Meta AI": "https://engineering.fb.com/category/ml-applications/feed/",
    "Microsoft AI": "https://blogs.microsoft.com/ai/feed/",
    "AWS AI": "https://aws.amazon.com/blogs/machine-learning/feed/",
    "Hugging Face": "https://huggingface.co/blog/feed.xml",
    "PyTorch": "https://pytorch.org/blog/feed.xml",
    "Google AI": "https://blog.google/technology/ai/rss/",
}

# GitHub repos to track for releases — Applied AI Engineer toolchain
GITHUB_REPOS = [
    "openai/openai-python",
    "anthropics/anthropic-sdk-python",
    "langchain-ai/langchain",
    "BerriAI/litellm",
    "vllm-project/vllm",
    "ggerganov/llama.cpp",
    "microsoft/playwright-python",
    "browser-use/browser-use",
    "run-llama/llama_index",
    "unslothai/unsloth",
]

# Hacker News filter keywords — Applied AI Engineer topics
HN_KEYWORDS = [
    # Models & APIs
    "openai api", "anthropic api", "claude api", "gemini api",
    "model release", "fine-tuning", "LoRA", "QLoRA",
    # Frameworks & tools
    "langchain", "llamaindex", "autogen", "crewai", "litellm",
    "vllm", "ollama", "llama.cpp", "unsloth",
    # Patterns
    "RAG", "retrieval augmented", "vector database", "embeddings",
    "function calling", "tool use", "multi-agent",
    # Computer use / agents
    "computer use", "browser use", "gui agent", "web agent",
    "playwright", "autonomous agent", "agentic",
    # Deployment
    "quantization", "inference server", "model serving",
]
HN_MIN_SCORE = 100
HN_MAX_STORIES = 5

# Hugging Face Daily Papers settings
HF_MIN_UPVOTES = 10
HF_MAX_PAPERS = 5
