<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/deps-3-lightgrey" alt="3 dependencies">
</p>

<p align="center">
  <a href="README.md">English</a>
</p>

# DeDoldrums

> **Hold your shore through the storm.**
>
> *The streaked shearwater survives typhoons not by strength, but by bearings.*
>
> **Don't flee uncertainty. Don't chase it. Navigate it, with the shore in mind.**

一个研究 agent。报告里的关键论断没有来源、没被挑战过，它就不出报告。

成年白额鹱能够判断陆地的方位，缺乏这种方位感的幼鸟更容易在风暴后迷航。DeDoldrums 为议题建立同样的方位感：先画出矛盾地图，再选择审慎的航线。

基于 [GenericAgent](https://github.com/lsdefine/GenericAgent) 构建，受 [STORM](https://arxiv.org/abs/2402.14207) 启发。

## 检查机制

多数研究 agent 的流程是搜索、摘要、引用三步。这个项目在中间加了两处代码级检查，不依赖模型自觉。

第一处位于报告生成之前。综合完成后，状态机不会进入报告阶段，直到两条同时满足：至少一条发现被 `challenge` 工具挑过问题，`document_audit` 通过或记录了具体的降级理由。判定在 `handler.py:343`，是一个 `return None`，提示词层面的绕过对它无效。被标出问题的发现会带标记进入最终简报。

第二处是论断的来源记录。每条论断入库时带来源 URL 和置信度，缺来源的在入库时自动降为「猜测」（`tools.py:60`）。引用核对因此是查表，不依赖模型回忆。

## 管线

```
Stage 0    找视角       搜这个题目，生成它自己的视角
Stage 1    多视角扫描   扇出，一个视角一个子代理
Stage 2    矛盾地图     哪里一致、哪里冲突、哪里一起漏了
Stage 3    综合         跨视角连接，出结构化简报
Stage 3.5  挑战与审计   没挑过、没审过就停在这
Stage 4    最终简报
```

Stage 3.5 并发执行四种挑战：逻辑漏洞、隐藏假设、缺失证据、替代解释。挑战交给独立的评审角色执行；带 `skeleton` 时先把论断剥成逻辑骨架再评，带 `grounding` 时先检索一手来源再评。

## 安装

```bash
git clone https://github.com/inoribea/DeDoldrums.git && cd DeDoldrums
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt                     # 3 个包
cp .env.example .env
```

### 命令行

```bash
python main.py "量子计算对 RSA 的真实威胁时间线是什么？"
python main.py --goal --budget 30 "比较可行的 AGI 治理框架"
```

### 网页

```bash
python bridge.py                     # → http://127.0.0.1:18765
```

管线实时可视化，思考日志可折叠，输出走流式。

### Docker

```bash
docker compose up -d                 # → http://localhost:18765
```

`docker-compose.yml` 把 `./memory/` 挂成卷，重启后知识还在。

## 配置

四个角色可以分别指定模型，格式 `提供商/模型ID`。

```bash
LLM_TOOL_CALLING=openai/gpt-5.5              # 调度，工具选择
LLM_CREATIVE=anthropic/claude-sonnet-5       # 视角发现，发散
LLM_CONVERSATIONAL=openai/gpt-5.5-mini       # 交互，收尾报告
LLM_CONTENT_REVIEW=openai/gpt-5.5            # 挑战与审计
```

未单独配置的角色沿用 `LLM_TOOL_CALLING` 的模型，因此默认情况下评审与调度使用同一个模型。需要跨模型家族评审时，把 `LLM_CONTENT_REVIEW` 指向另一家的模型。

支持的提供商有七个（OpenAI、Anthropic、DeepSeek、Kimi、智谱、Google、任意 OpenAI 兼容），对应五种 API 形态。调用通过 httpx 直接发 HTTP 请求，不依赖各家 SDK。

## 搜索

默认使用 DuckDuckGo 的 HTML 接口：不需要 key，不需要注册，也没有额度限制，轻量项目不必额外开搜索账号。

在 `.env` 中配置 `TAVILY_API_KEY` 后改为调用 Tavily。结果更干净，403 也更少，代价是免费额度有限（每月 1000 次查询）。Tavily 请求失败或返回空结果时会打印一条 warning 并回落到 DuckDuckGo，不会中断整轮研究。

两个后端都受速率限制影响。DuckDuckGo 返回空列表时，对应的透镜拿不到检索材料，只能依赖模型已有知识，这部分内容在简报里通常以「猜测」标注。

## 工具

| 工具 | 做什么 |
|:---|:---|
| `explore` | 搜索（Tavily 或 DuckDuckGo）、记忆检索、指定 URL 深读 |
| `reflect` | 拿一个透镜（动态或静态）重新看已有发现 |
| `challenge` | 四模式对抗：逻辑、假设、证据、替代解释，并发执行 |
| `crystallize` | 把值得留下的洞察写进分层记忆，跨会话复用 |
| `sub_research` | 扇出子代理，按透镜预取搜索后并发做单轮分析，每个任务最多回传 10 条 `(claim, source_url, confidence)` |
| `document_audit` | 出简报前对整份文档过六项：来源可定位、反例、盲点诚实度、标签正确、透镜覆盖、claim-source 支持度。每条 claim 判成 supported / weakly_supported / unsupported / wrong_source / missing_source |

## 目录

```
├── agent_loop.py       异步主循环（LLM → 调度 → 阶段推进）
├── handler.py          工具路由 + 4.5 阶段状态机
├── tools.py            explore / reflect / challenge / crystallize / sub_research / document_audit
├── llm.py              五种后端 × 七个提供商，角色级 LLMRouter
├── memory.py           L0-L4 分层扁平文件记忆
├── lenses.py           动态视角发现 + 9 透镜静态库
├── prompts.py          各阶段 prompt 模板（中文）
├── goal_mode.py        带预算的自驱深化循环
├── main.py             命令行入口
├── config.py           角色级配置 + 提供商解析
├── bridge.py           aiohttp HTTP+SSE 服务 + 静态前端
├── launch.py           一键拉起 bridge 和 Telegram / Discord bot
├── adapters/           Telegram / Discord 适配
├── vercel/             Next.js 14 + shadcn/ui 前端和 API 代理
├── Dockerfile / docker-compose.yml / systemd/
└── tests/              管线、工具、搜索后端、审计
```

## 背景

管线沿用 STORM 的四段结构，改动集中在两处：视角由实时搜索结果生成，不从固定列表里挑；对抗检查放在综合之后。GenericAgent 提供 `StepOutcome` 派发、Goal Mode 和分层记忆的骨架。可选的人工检查点来自 Co-STORM。报告前那道检查的 generator/verifier 思路来自 Caesar（Liang et al., 2026）。社区衍生版 [storm-research-method](https://github.com/kamilwpaczce-svg/storm-research-method) 贡献了矛盾映射的做法。

## 2026 年的两篇预印本

下面两篇预印本讨论的是同一类失败模式，本项目完成后才检索到。

[**From Fluent to Verifiable**](https://arxiv.org/abs/2602.13855) 认为报告生成成本下降后，瓶颈转移到可审计性，并主张直接度量四项指标：来源覆盖率、来源可靠性、矛盾透明度、审计成本。

[**Cited but Not Verified**](https://arxiv.org/abs/2605.06635) 测试了 14 个模型：链接可访问率超过 94%，主题相关率超过 80%，但被引页面真正支持原断言的仅 39% 到 77%。另一项消融显示，工具调用从 2 次增加到 150 次时，事实核查准确率平均下降 42%。

`document_audit` 与子代理回传上限 10 条对应上述两类问题。代码未取自这两篇论文。

## 已知限制

- 没有基准测试结果。未在 DeepResearch Bench 或 GAIA 上运行，无法证明报告质量优于其他系统。可以确认的只是它会标出自身证据较弱的部分。
- 审计覆盖有上限。claim 与来源的比对每轮最多检查 5 条（`tools.py:56`），其余标记为 `weakly_supported`，不计为已验证。这是成本与覆盖的折中，长报告只能得到部分覆盖。
- 子代理只运行单轮。`sub_research` 为每个透镜预取一次搜索并调用模型一次，没有工具循环、追问或页面读取。
- 评审仍然是模型。`skeleton` 减少措辞层面的锚定，`grounding` 把检索到的原文交给评审，但同族模型的肯定不构成独立验证。提示词和简报中的引用标注都会说明这一点。
- 搜索后端受速率限制影响，见上。

## 致谢

[GenericAgent](https://github.com/lsdefine/GenericAgent)：`StepOutcome` 派发、Goal Mode、分层记忆的骨架都直接搬自它。

[STORM](https://arxiv.org/abs/2402.14207)（Shao et al., NAACL 2024）：多视角研究的框架。

[Co-STORM](https://arxiv.org/abs/2408.15232)（Jiang et al., EMNLP 2024, Stanford OVAL）：人类参与和引导那条线，人工检查点从这里来。

**Caesar**（Liang et al., 2026）：generator/verifier 对抗循环，报告前那道检查从这里来。
