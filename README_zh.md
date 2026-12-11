<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/deps-3-lightgrey" alt="3 dependencies">
</p>

<p align="center">
  <a href="README.md">English</a>
</p>

# DeDoldrums

> **Know your shore by storm.**
>
> *The streaked shearwater survives typhoons not by bravery, but by bearings.*
>
> **Don't flee uncertainty. Don't chase it. Navigate it—with the shore in mind.**

一个研究 agent。报告里的关键论断没有来源、没被挑战过，它就不出报告。

成年白额鹱能够判断陆地的方位，缺乏这种方位感的幼鸟更容易在风暴后迷航。DeDoldrums 为议题建立同样的方位感：先画出矛盾地图，再选择审慎的航线。

基于 [GenericAgent](https://github.com/lsdefine/GenericAgent) 构建，受 [STORM](https://arxiv.org/abs/2402.14207) 启发。

## 会拦住你的两件事

多数研究 agent 停在搜索、摘要、引用。这里有两处是真的会拦住人，写死在代码里，不是提示词里求模型配合。

**报告前的那道检查。** 综合完之后，状态机不会往下走，除非两件事同时成立：至少一条发现被 `challenge` 工具挑过毛病，并且 `document_audit` 要么通过、要么留下一条具体的降级理由。判断在 `handler.py:343`，写的是 `return None`。「请仔细检查一下」这种话模型可以不理，走不到下一阶段是真的走不到。被挑出问题的发现会带着标记进最终简报。

**每条断言的记录。** 论断入库时带来源 URL 和置信度。没来源的，进库那一刻自动降成「猜测」（`tools.py:60`）。所以接地是查账，不是指望模型自己记得引用过什么。

## 管线

```
Stage 0    找视角       搜这个题目，生成它自己的视角
Stage 1    多视角扫描   扇出，一个视角一个子代理
Stage 2    矛盾地图     哪里一致、哪里冲突、哪里一起漏了
Stage 3    综合         跨视角连接，出结构化简报
Stage 3.5  挑战与审计   没挑过、没审过就停在这
Stage 4    最终简报
```

Stage 3.5 会并发跑四种挑战：逻辑漏洞、隐藏假设、缺失证据、替代解释。挑战默认交给独立的评审角色；带 `skeleton` 时先把论断剥成逻辑骨架再评，带 `grounding` 时先检索一手来源再评。

## 跑起来

```bash
git clone https://github.com/inoribea/DeDoldrums.git && cd DeDoldrums
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt                     # 3 个包
cp .env.example .env
```

命令行：

```bash
python main.py "量子计算对 RSA 的真实威胁时间线是什么？"
python main.py --goal --budget 30 "比较可行的 AGI 治理框架"
```

网页：

```bash
python bridge.py                     # → http://127.0.0.1:18765
```

管线实时可视化，思考日志可折叠，输出走流式。

Docker：

```bash
docker compose up -d                 # → http://localhost:18765
```

`docker-compose.yml` 把 `./memory/` 挂成卷，重启后知识还在。

## 配置

四个角色可以各用各的模型，格式 `提供商/模型ID`。

```bash
LLM_TOOL_CALLING=openai/gpt-5.5              # 调度，工具选择
LLM_CREATIVE=anthropic/claude-sonnet-5       # 视角发现，发散
LLM_CONVERSATIONAL=openai/gpt-5.5-mini       # 交互，收尾报告
LLM_CONTENT_REVIEW=openai/gpt-5.5            # 挑战与审计
```

没配的角色跟着 `LLM_TOOL_CALLING` 走。也就是说，你不显式指别的模型，评审和调度就是同一个模型，这比双家族互评弱一档。在意的话就配。

支持的提供商有七个（OpenAI、Anthropic、DeepSeek、Kimi、智谱、Google、任意 OpenAI 兼容），对应五种 API 形态。调用直接用 httpx 打 HTTP，不套 SDK。

## 搜索

默认走 DuckDuckGo 的 HTML 接口。不用 key，不用注册，没有额度，轻量项目不必先去哪个平台开户。

`.env` 里填了 `TAVILY_API_KEY` 就改走 Tavily。返回更干净，也更少撞 403，代价是免费额度有限，每月 1000 次查询。填了但请求失败、或者返回空结果，会打一条 warning 再回落到 DuckDuckGo，不会让整轮研究崩掉。

两条路都怕限流。DDG 返回空列表的时候，那个视角就没有材料可用，只剩模型自己的记忆，简报里会因此多出几条「猜测」。

## 工具

| 工具 | 做什么 |
|:---|:---|
| `explore` | 搜索（Tavily 或 DuckDuckGo）、记忆检索、指定 URL 深读 |
| `reflect` | 拿一个透镜（动态或静态）重新看已有发现 |
| `challenge` | 四模式对抗：逻辑、假设、证据、替代解释，并发跑 |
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

管线是 STORM 的四段结构，改了两处：视角从实时搜索结果生成，不从固定列表里挑；对抗检查放在综合之后。GenericAgent 给的是 `StepOutcome` 派发、Goal Mode 和分层记忆的骨架。可选的人工检查点来自 Co-STORM。报告前那道检查的 generator/verifier 思路来自 Caesar（Liang et al., 2026）。社区衍生版 [storm-research-method](https://github.com/kamilwpaczce-svg/storm-research-method) 贡献了矛盾映射的做法。

## 2026 的两篇论文

这两篇是做完才看到的，说的正是这个仓库想解决的问题。

[**From Fluent to Verifiable**](https://arxiv.org/abs/2602.13855) 认为报告变便宜之后，瓶颈转移到可审计性，应该直接量：来源覆盖率、来源可靠性、矛盾透明度、审计成本。

[**Cited but Not Verified**](https://arxiv.org/abs/2605.06635) 测了 14 个模型：链接能打开的比例超过 94%，主题相关超过 80%，但被引页面真的支持那句断言的只有 39% 到 77%。它还发现工具调用从 2 次涨到 150 次，事实核查准确率平均掉 42%，搜得越多引用越不准。

`document_audit` 和子代理回传上限 10 条，针对的就是这两个问题。代码没有一处来自这两篇。

## 边界

几件它不做的事，免得你自己撞上。

- 没有跑分。没上过 DeepResearch Bench 或 GAIA，所以没有任何证据说它写的报告比别家好。它能给的说法小一点：它会告诉你自己的证据弱在哪。
- 审计是有界的。claim 和来源的比对一轮只查 5 条（`tools.py:56`），后面的标 `weakly_supported`，不算验过。这是拿成本换覆盖，报告一长就只有部分覆盖。
- 子代理只有一轮。`sub_research` 给每个视角预取一次搜索，问模型一次。没有工具循环，没有追问，子代理不读页面。
- 评审还是模型。`skeleton` 能切掉措辞层的锚定，`grounding` 能把检索到的原文摆到评审面前，但同族模型说你对，不算独立验证。提示词里写了这句，简报里的引用标注也写了。
- 限流会掐搜索。DDG 尤其容易，见上。

这些不是路线图，是今天仓库里的样子。

## 致谢

[GenericAgent](https://github.com/lsdefine/GenericAgent)：`StepOutcome` 派发、Goal Mode、分层记忆的骨架都直接搬自它。

[STORM](https://arxiv.org/abs/2402.14207)（Shao et al., NAACL 2024）：多视角研究的框架。

[Co-STORM](https://arxiv.org/abs/2408.15232)（Jiang et al., EMNLP 2024, Stanford OVAL）：人类参与和引导那条线，人工检查点从这里来。

**Caesar**（Liang et al., 2026）：generator/verifier 对抗循环，报告前那道检查从这里来。

## 许可

[MIT](LICENSE)
