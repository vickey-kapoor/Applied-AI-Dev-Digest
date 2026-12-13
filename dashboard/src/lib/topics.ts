export interface Topic {
  id: string;
  name: string;
  description: string;
  category: "core" | "applied" | "emerging";
  keywords: string[];
  defaultEnabled: boolean;
}

export type TopicConfig = Record<string, boolean>;

export const TOPICS: Topic[] = [
  {
    id: "computer_use",
    name: "Computer Use Agents",
    description: "Browser/GUI/desktop automation agents (WebArena, OSWorld, ScreenSpot, Mind2Web, Playwright, Puppeteer, Selenium, etc.)",
    category: "core",
    keywords: [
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
    ],
    defaultEnabled: true,
  },
  // Core
  {
    id: "models",
    name: "New Model Releases",
    description: "New models from major labs — GPT, Claude, Gemini, Llama, Mistral, DeepSeek, Gemma",
    category: "core",
    keywords: ["GPT", "Claude", "Gemini", "Llama", "Mistral", "DeepSeek", "Gemma", "model release", "system card"],
    defaultEnabled: true,
  },
  {
    id: "apis",
    name: "API & SDK Updates",
    description: "API changes, new SDK versions, breaking changes, deprecations, MCP",
    category: "core",
    keywords: ["API", "SDK", "endpoint", "breaking change", "deprecation", "MCP", "WebSockets"],
    defaultEnabled: true,
  },
  {
    id: "frameworks",
    name: "Dev Frameworks",
    description: "Updates to LangChain, LangGraph, LlamaIndex, AutoGen, CrewAI, and agent frameworks",
    category: "core",
    keywords: ["LangChain", "LangGraph", "LlamaIndex", "AutoGen", "CrewAI", "Strands Agents", "agent framework", "LLM framework"],
    defaultEnabled: true,
  },
  // Applied
  {
    id: "inference",
    name: "Inference & Deployment",
    description: "vLLM, SGLang, Ollama, TensorRT, quantization, model serving",
    category: "applied",
    keywords: ["vLLM", "Ollama", "TensorRT", "quantization", "model serving", "inference", "MXFP8", "NVFP4", "SGLang"],
    defaultEnabled: true,
  },
  {
    id: "finetuning",
    name: "Fine-tuning & Training",
    description: "Fine-tuning techniques, LoRA, QLoRA, Unsloth, PEFT, distributed training",
    category: "applied",
    keywords: ["fine-tuning", "LoRA", "QLoRA", "Unsloth", "PEFT", "distributed training", "post-training", "RL training", "DiLoCo", "AutoSP", "sequence-parallel"],
    defaultEnabled: true,
  },
  {
    id: "rag",
    name: "RAG & Memory",
    description: "Retrieval-augmented generation, vector databases, embeddings, rerankers, agent memory",
    category: "applied",
    keywords: ["RAG", "retrieval", "vector database", "embedding", "reranker", "context management", "agent memory", "memory layer"],
    defaultEnabled: true,
  },
  {
    id: "agents",
    name: "AI Agents",
    description: "Agent architectures, harnesses, tool use, evals, and benchmarks",
    category: "applied",
    keywords: ["agent", "tool use", "multi-agent", "autonomous agent", "agentic", "agent harness", "evals", "benchmark", "TerminalBench", "SWE-bench"],
    defaultEnabled: true,
  },
  {
    id: "opensource",
    name: "Open Source Releases",
    description: "Notable open source and open weight model releases",
    category: "applied",
    keywords: ["open source", "open weights", "Apache", "MIT license"],
    defaultEnabled: false,
  },
  // Emerging
  {
    id: "safety",
    name: "Safety & Alignment",
    description: "AI safety research, alignment techniques, red-teaming, guardrails",
    category: "emerging",
    keywords: ["safety", "alignment", "jailbreak", "red-teaming", "guardrails"],
    defaultEnabled: false,
  },
  {
    id: "hardware",
    name: "Hardware & Efficiency",
    description: "GPU, TPU, custom chips, CUDA updates, inference cost optimization",
    category: "emerging",
    keywords: ["GPU", "TPU", "chip", "CUDA", "inference cost", "hardware"],
    defaultEnabled: false,
  },
];

/** Badge colors for category labels (used in history + stats pages) */
export const CATEGORY_BADGE_COLORS: Record<Topic["category"], string> = {
  core: "bg-blue-100 text-blue-800 dark:bg-blue-900/40 dark:text-blue-300",
  applied: "bg-purple-100 text-purple-800 dark:bg-purple-900/40 dark:text-purple-300",
  emerging: "bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300",
};

/** Progress bar fill colors (used in stats page) */
export const CATEGORY_BAR_COLORS: Record<Topic["category"], string> = {
  core: "bg-primary",
  applied: "bg-purple-500",
  emerging: "bg-amber-500",
};

/** Inline text colors for category tags (used in stats page) */
export const CATEGORY_TAG_COLORS: Record<Topic["category"], string> = {
  core: "text-blue-600 dark:text-blue-400",
  applied: "text-purple-600 dark:text-purple-400",
  emerging: "text-amber-600 dark:text-amber-400",
};

const CATEGORY_LABELS: Record<Topic["category"], string> = {
  core: "Core",
  applied: "Applied",
  emerging: "Emerging",
};

export function getCategoryLabel(category: Topic["category"]): string {
  return CATEGORY_LABELS[category];
}

export function getDefaultTopicConfig(): TopicConfig {
  const config: TopicConfig = {};
  for (const topic of TOPICS) {
    config[topic.id] = topic.defaultEnabled;
  }
  return config;
}

export function getActiveKeywords(config: TopicConfig): string[] {
  const keywords = new Set<string>();
  for (const topic of TOPICS) {
    if (config[topic.id]) {
      for (const kw of topic.keywords) {
        keywords.add(kw);
      }
    }
  }
  return [...keywords].sort();
}
