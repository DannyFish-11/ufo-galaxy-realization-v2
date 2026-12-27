"""云端厂商与型号的**唯一权威**表。

## 为什么它自己一个文件

这张表原来长在 ``core/multi_llm_router.py`` 里。2026-09-04 一轮复核之后它涨到
四百多行 —— 涨的几乎全是**核实出处**:哪个型号什么时候发布、价格从哪查到的、
哪个已经退役、哪个查不到一手来源所以故意没登记。那些字不是注释噪音,是这张表
唯一的保鲜机制:没有它们,下一个人无从判断某条是"刚核过"还是"三年前写的"。

于是复杂度门红了。抬基线是把问题记下来当没发生;拆出来才是解决 —— 路由器
那个文件本来就该是"怎么选",不该同时是"有哪些"。

导入路径没变:``multi_llm_router`` 仍然 re-export ``PROVIDER_REGISTRY``,仓库里
二十来处 ``from core.multi_llm_router import PROVIDER_REGISTRY`` 一处都不用改。
新代码建议直接从这里导。

## 改这张表之前先读这几条

* **不准凭命名惯例猜型号串。** 猜出来的串会注册成功、选路成功,一直到真发请求
  才 404 —— 而那时用户看到的只是"模型没回话"。没有一手来源就不登记,并在原地
  写明为什么不登记(现成的例子:mistral-5-flash,只在一个第三方包里出现过)。
* **退役的要删,并把出处留在注释里。** 只删不写,下一个人会好心加回来。
  ``tests/test_model_ids_have_one_authority.py`` 盯着退役名单。
* **``default_model`` 必须在自己的 ``models`` 里。** 同一道门管这条。
* **``cost_in`` / ``cost_out`` 跟着 ``default_model`` 走**,单位是每 1K token 的
  美元。它驱动 cost_budget SLO:算贵了顶多提前降级,算便宜了会让真实花费超预算
  却不触发保护 —— 两种错法不对等,遇到分档定价一律往贵了登记。
* **别在别处再存一份型号表。** 这个仓库已经因为这件事栽过三次(见那道门的说明)。
"""

from typing import Any, Dict, List

#: 2026-12-26 全表复核。依据三路对照:各家官方文档(逐家搜官方域名)、官方 SDK 包里写死的型号清单
#: (openai 3.76.1 / anthropic 2.25.0 / google-genai 3.12.0)、LiteLLM 1.115.1 的价目表(每条带官方出处)。
#: 每家只留「现役」和「上一代回退」。这一轮删掉的两类都不要加回来:
#:   已下线 —— mimo-v2.5-*、llama-3.3-70b-versatile、kimi-k2.5 / k2.6、moonshot-v1-*、deepseek-v4-flash、
#:             gemini-2.5-pro、qwen3-235b-a22b、mistral-large-2 / medium-3;日期与出处见
#:             tests/test_model_ids_have_one_authority.py 的退役名单
#:   查无出处 —— gemini-3.5-pro、qwen3.8-coder / qwen3.7-coder、glm-5.1-flash、step-3.7-turbo / -mini、
#:             mimo-v2.5-standard / -lite、step-2.5-realtime:这一轮在官方清单里都找不到,选中多半是 404
PROVIDER_REGISTRY: List[Dict[str, Any]] = [
    {
        # GPT-6 系各型号分开迭代,名字里的小版本号不同步,这是官方的编排,不是漏改:
        #   gpt-6.3-astra 最强($8/$40) · gpt-6.2-sol 主力($2/$10) · gpt-6.1-terra 均衡($1/$5) · gpt-6-luna 快档($0.1/$0.5)
        # 它们的工具都要走 Responses(见 MODEL_QUIRKS)。5.6 一代留着:只有 chat/completions 的中转站上工具照常能用。
        # 超过 272K 上下文加价(sol $4/$15),按贵的那档登记。gpt-4o 2027-01-14 下线,不再列。
        "name": "openai",
        "env_key": "OPENAI_API_KEY",
        "base_url": "https://api.openai.com/v1",
        "base_env": "OPENAI_API_BASE",
        "base_key": "openai_base",
        "supports_responses": True,
        "models": [
            "gpt-6.3-astra",
            "gpt-6.2-sol",
            "gpt-6.1-terra",
            "gpt-6-luna",
            "gpt-5.6",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
        ],
        "default_model": "gpt-6.2-sol",
        # 双工(语音实时)型号走 Realtime WebSocket,与文本型号分开列:接口不同,下线节奏也不同。
        # 音频计价与文本不同轴,cost_in/cost_out 表示不了,不硬填。初代 gpt-realtime 2027-01-20 下线,
        # gpt-realtime-2 是 2027-06-01。
        "realtime_models": ["gpt-realtime-2.1", "gpt-realtime-2.1-mini", "gpt-realtime-2"],
        "default_realtime_model": "gpt-realtime-2.1",
        "audio_model": "gpt-audio-1.5",  # chat/completions 上听声音用的;gpt-4o-audio-preview 2026-05-07 已停
        "cost_in": 0.004,
        "cost_out": 0.015,
        "extra": {"multimodal": True},
    },
    {
        # 无日期 ID 本身就是固定快照(官方明说不改既有 ID 的权重),钉死不会被悄悄换模型。四档:
        #   fable-5-2 最强($8/$40) · opus-5-6 复杂任务($4/$20) · sonnet-5-6 平衡($2/$10,默认) · haiku-5-5 最快($0.1/$0.5)
        # fable-5-2 与 opus-5-6 要求账号保留数据 30 天;签了零保留协议的账号会 400,那种账号用 5-5 一代。
        "name": "anthropic",
        "env_key": "ANTHROPIC_API_KEY",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "models": [
            "claude-fable-5-2",
            "claude-opus-5-6",
            "claude-sonnet-5-6",
            "claude-haiku-5-5",
            "claude-opus-5-5",
            "claude-sonnet-5-5",
        ],
        "default_model": "claude-sonnet-5-6",
        "cost_in": 0.002,
        "cost_out": 0.010,
        "extra": {"multimodal": True},
    },
    {
        # Gemini 4 不叫 pro / flash,四个名字:carbon($4/$20) · neon($3/$15) · hydrogen($1.5/$7.5,2026-11-12);
        # argon 已停用、自动转到 carbon,不列。3.8-flash 仍是现役快档($0.75/$3.75,2027-01-01 起 $1.5/$7.5)。
        "name": "google",
        "env_key": "GOOGLE_API_KEY",
        "alt_env": ["GEMINI_API_KEY"],
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models": [
            "gemini-4-carbon",
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.5-flash-lite",
        ],
        "default_model": "gemini-4-hydrogen",
        # Live API(BidiGenerateContent)。官方现在推荐 gemini-live-1,但它还不支持带模型发言的历史,
        # 「一轮说完」的信号也换了含义;对已经接好的接口,官方给的原样可换的那个是 gemini-4-live,所以默认取它。
        "realtime_models": ["gemini-4-live", "gemini-live-1", "gemini-3.8-live"],
        "default_realtime_model": "gemini-4-live",
        # 接口版本做成字段:它历史上换过,写死在 URL 里会再次悄悄过期。
        "realtime_api_version": "v1beta",
        "cost_in": 0.0015,
        "cost_out": 0.0075,
        "extra": {"multimodal": True},
    },
    {
        # 500K 上下文;超过 200K 从 $2/$6 翻倍到 $4/$12,按贵的那档登记(docs.x.ai)。
        "name": "xai",
        "env_key": "XAI_API_KEY",
        "base_url": "https://api.x.ai/v1",
        "models": ["grok-4.7", "grok-4.6"],
        "default_model": "grok-4.7",
        "cost_in": 0.004,
        "cost_out": 0.012,
        "extra": {"multimodal": True},
    },
    {
        # ── Meta:Muse Spark(闭源 agentic 线),**不是** Llama ────────────────
        #
        # 这一条被删过一次又加回来,过程本身值得记下来,免得下一个人重蹈:
        #
        # 2026-09-06 我把整条 meta 删了,理由是「Llama API 公测 2026-07-06 关停」。
        # **那个事实是真的,但它说的是另一条产品线。** Meta 有两条:
        #   · Llama —— 开放权重,自家的 llama.developer.meta.com API 确实已关停,
        #     官方引导改用第三方(本仓的 groq / openrouter 就是那条路);
        #   · **Muse Spark** —— 闭源 agentic 模型线,走 **Meta Model API**
        #     (api.meta.ai),活得好好的,2026-09-02 刚发 1.3。
        # 拿前者的关停去删后者,是把两个同名不同物的东西当成了一个。
        #
        # 更早还有一次反向的错:某一版把这条的型号从 muse-spark 改成了 Llama-4,
        # 注释写「"muse-spark" 并非真实模型」。那句话是错的 —— 它一直是真的,
        # 而且是这条 provider 本来的主角。两次错的根都一样:**没有分清 Meta 的
        # 两条线**。所以这段注释写长一点,让下一个人一眼看见这里有个坑。
        #
        # 现役三档(dev.meta.ai/docs):muse-wonder-1.0 复杂、长时程编码($4/$20) ·
        # muse-spark-1.3 主力($1.25/$4.25) · muse-ember-1.1 最省的推理档。
        # 它同时讲 Chat Completions 和 Responses,下面的 supports_responses 就是依据。
        "name": "meta",
        "env_key": "META_API_KEY",
        "base_url": "https://api.meta.ai/v1",
        "models": ["muse-spark-1.3", "muse-wonder-1.0", "muse-ember-1.1"],
        "default_model": "muse-spark-1.3",
        "cost_in": 0.00125,
        "cost_out": 0.00425,
        "supports_responses": True,
        "extra": {"multimodal": True, "supports_tools": True},
    },
    {
        # agnes-3.0-flash:512K 上下文,标价 $0.05/$0.15,官方现在免费(wiki.agnes-ai.com/en/docs/pricing)。
        # agnes-3.0-pro 官方页面还写着 coming soon,不登记。图像/视频型号不入聊天路由。
        "name": "agnes",
        "env_key": "AGNES_API_KEY",
        "base_url": "https://apihub.agnes-ai.com/v1",
        "models": ["agnes-3.0-flash", "agnes-2.5-flash"],
        "default_model": "agnes-3.0-flash",
        "cost_in": 0.0,
        "cost_out": 0.0,
        "extra": {"multimodal": True, "supports_vision": True, "supports_tools": True},
    },
    {
        # mistral-large-4(2026-10-29 正式版,1M 上下文,$0.7/$2.1)。medium-3-5 2027-04-30 下线,官方指定由它接替。
        "name": "mistral",
        "env_key": "MISTRAL_API_KEY",
        "base_url": "https://api.mistral.ai/v1",
        "models": ["mistral-large-4", "mistral-small-latest", "mistral-medium-3-5"],
        "default_model": "mistral-large-4",
        "cost_in": 0.0007,
        "cost_out": 0.0021,
        "extra": {"multimodal": True},
    },
    {
        # deepseek-flash 是滚动名,2026-12-14 起指向 V4.1-Flash-1214:能看图,官方一度要拿它整个替掉 v4-pro。
        # 分时段定价,按高峰价登记($0.3/$1.2;v4-pro 是 $1.32/$3.96)。
        # 官方原生支持 Responses 格式(api-docs.deepseek.com/guides/responses_api)。
        "name": "deepseek",
        "env_key": "DEEPSEEK_API_KEY",
        "base_url": "https://api.deepseek.com/v1",
        "supports_responses": True,
        "models": ["deepseek-flash", "deepseek-v4-pro"],
        "default_model": "deepseek-flash",
        "cost_in": 0.0003,
        "cost_out": 0.0012,
        "extra": {"multimodal": True},
    },
    {
        # qwen4-max 2026-11-16 上线(旗舰多模态,$1.5/$4.5)。官方不再单出 coder 档,写代码也推荐用通用旗舰。
        "name": "qwen",
        "env_key": "QWEN_API_KEY",
        "alt_env": ["DASHSCOPE_API_KEY"],
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen4-max", "qwen3.8-flash", "qwen3.8-max"],
        "default_model": "qwen4-max",
        # 实时语音 + 画面(wss://dashscope.aliyuncs.com/api-ws/v1/realtime),国内直连,按量计费。
        # 音色从阿里自己的 AgentScope 型号卡取;一条会话最长 2 小时。
        "realtime_models": ["qwen3.8-omni-flash-realtime", "qwen3.5-omni-plus-realtime", "qwen3.5-omni-flash-realtime"],
        "default_realtime_model": "qwen3.8-omni-flash-realtime",
        "default_realtime_voice": "Tina",
        "cost_in": 0.0015,
        "cost_out": 0.0045,
        "extra": {"multimodal": True},
    },
    {
        # glm-5.4:1M 上下文,图/视频/文件输入,$1.4/$4.4。5.3 起强制思考,传 thinking.type=disabled 会失败 ——
        # 本仓从不发这个字段;以后想加「关掉思考」开关的人注意。
        "name": "zhipu",
        "env_key": "ZHIPU_API_KEY",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        # 海外用同构端点 api.z.ai:只有域名不同,所以用 base_env/base_key 覆盖,不另开一条 provider。
        # 换地址会被 core.endpoint_admission 判成 ``overridden`` 并留痕,这正是要的。
        "base_env": "ZHIPU_API_BASE",
        "base_key": "zhipu_base",
        # 出站白名单要认得这个主机,否则按上面那条把地址指到官方海外端点会被自己的闸拦下。
        "alt_base_urls": ["https://api.z.ai/api/paas/v4"],
        "models": ["glm-5.4", "glm-5.3-flash", "glm-5.3"],
        "default_model": "glm-5.4",
        "cost_in": 0.0014,
        "cost_out": 0.0044,
        "extra": {"multimodal": True},
    },
    {
        # GLM 编码套餐(GLM Coding Plan,2026-08-15 联网核实)——**独立条目**,
        # 不是给上面 zhipu 顺手加个型号那么简单,三处结构性差异决定了它必须分开:
        #
        # 1. base_url 不同:编码套餐专属端点 /api/coding/paas/v4,不是通用端点
        #    /api/paas/v4。同一个 API Key 打错端点一样 404——这正是把它错放进
        #    zhipu.models 会踩的坑。
        # 2. 计费方式不同:这不是这份 registry 里其它条目那种按 token 计价——它是
        #    订阅制月费(Lite $18 / Pro $80 / Max $168,年付打七折左右,按官方站点
        #    截至复查时的定价页)。cost_in/cost_out 折算不出有意义的"每千 token"
        #    数字,所以下面两个值不是真定价,是**故意设高的哨兵**(远高于本 registry
        #    任何真实按 token 计价的条目)——ProviderConfig 的字段类型是 float,
        #    传 None 会在 _cost_ordered_ladder() 的 sort/求和里直接 TypeError
        #    (写这条时先踩了一遍这个坑,再改掉的)。哨兵值确保:就算它意外进了某个
        #    按成本排序的候选池,也绝不会因为"看起来最便宜"被排到前面。
        # 3. 使用范围不同:官方文档把它限定在"编码 agent 工作流"(仓库问答/代码
        #    生成/调试/修复/自动化开发),不是通用聊天端点。
        #
        # env_key 是独立的 ZHIPU_CODING_API_KEY,不沿用 ZHIPU_API_KEY——原因不是
        # 两把 key 在官方那边不能共用(官方文档说编码套餐同样用 BigModel 控制台
        # 生成的 key),而是本仓的 provider 注册逻辑(_register_from_registry)按
        # env_key 是否有值决定要不要激活这个 provider,并把它自动放进
        # _cost_ordered_ladder() 那样按成本排序的候选池——**不看这个 provider 是否
        # 出现在 PROVIDER_MODEL_MAP 或 config/llm_routing_policy.yaml 的任务路由
        # 优先级里**(第一版以为不接那两处就够,核对注册/候选池代码才发现不够,
        # 已改)。如果沿用 ZHIPU_API_KEY,任何配了普通 zhipu 聊天 key 的人都会被
        # 静默激活这个 provider——多数人没有编码套餐订阅,会白打一堆 403/404;
        # 少数真有订阅的人,也可能在没打算用编码配额的场景里被自动选中而悄悄烧掉
        # 配额。独立 env 名把"要不要接编码套餐"变成一次显式动作:同一串 key 值
        # 大可以填两遍,但填不填 ZHIPU_CODING_API_KEY 这件事必须是用户自己决定的。
        #
        # 残留限制(如实记录,没有假装解决了):真设了 ZHIPU_CODING_API_KEY 之后,
        # _cost_ordered_ladder() 仍然会把它当成任意任务类型的候选之一——那个方法
        # 按"已注册+有 key"筛选候选池,不看 provider 是不是该任务类型"该用的那家"。
        # 999.0 的哨兵价保证它排到候选梯队最后一档、绝不会被优先选中(已用
        # deepseek 同时配置的场景验证:候选梯队按成本升序是
        # [deepseek, zhipu_coding],不是反过来)——但极端情况下(所有真实
        # provider 都不可用,只有 zhipu_coding 配了 key)它仍可能被当成兜底调用去
        # 处理一次编码套餐 ToS 没打算覆盖的任务类型。把它限定到"只接编码类任务"
        # 需要改 _cost_ordered_ladder 本身按任务类型过滤候选池,那是比这次范围大
        # 得多的改动,没有一并做。
        "name": "zhipu_coding",
        "env_key": "ZHIPU_CODING_API_KEY",
        "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
        # 套餐里能用的型号跟着官方走(docs.bigmodel.cn/cn/coding-plan/latest-model)。
        # 注意这几个型号**同时**出现在上面的 zhipu 条目里 —— 那不是重复登记,
        # 是同一款模型的两条售卖路径(按 token 计价的通用端点 / 订阅制的编码端点),
        # base_url 与计费方式都不同,谁也替代不了谁。
        "models": ["glm-5.4", "glm-5.3-flash", "glm-5.3"],
        "default_model": "glm-5.4",
        "cost_in": 999.0,
        "cost_out": 999.0,
        "extra": {
            "multimodal": True
        },  # billing=订阅制/scope=编码 agent 限定,见上面注释；ProviderConfig 没有对应字段,不能塞进 extra
    },
    {
        # base 是 api.minimax.io/v1,不是旧的 api.minimax.chat。型号名大小写按官方。M4 $0.8/$3.1,1M 上下文。
        "name": "minimax",
        "env_key": "MINIMAX_API_KEY",
        "base_url": "https://api.minimax.io/v1",
        "models": ["MiniMax-M4", "MiniMax-M3.1-Flash", "MiniMax-M3"],
        "default_model": "MiniMax-M4",
        "cost_in": 0.0008,
        "cost_out": 0.0031,
        "extra": {"multimodal": True},
    },
    {
        # step-5 是旗舰(¥7/¥20 每百万),step-3.7-flash 是快档(¥1.35/¥8.1)。
        "name": "step",
        "env_key": "STEP_API_KEY",
        "base_url": "https://api.stepfun.com/v1",
        "models": ["step-5", "step-3.7-flash"],
        "default_model": "step-5",
        # 全双工:wss://api.stepfun.com/v1/realtime?model=<id>,协议与 OpenAI Realtime 同构。
        # stepaudio-3-realtime 2026-11-23 转正式;预览串 stepaudio-3-realtime-preview 官方要求
        # 2026-12-31 前换掉,之后下线,所以不留。
        "realtime_models": [
            "stepaudio-3-realtime",
            "stepaudio-2.5-realtime",
            "step-audio-2",
            "step-audio-2-mini",
        ],
        "default_realtime_model": "stepaudio-3-realtime",
        #: 阶跃的 realtime 要求**必须**给 voice。没有完整枚举可引,只钉默认值(stepaudio-3-realtime 文档示例用的那个)、不做白名单校验 ——
        #: 把一个没见过全集的清单写成校验,会把合法音色挡在外面。
        "default_realtime_voice": "linjiajiejie",
        "cost_in": 0.001,
        "cost_out": 0.0029,
        "extra": {"multimodal": True},
    },
    {
        # v2.5 全系 2026-10-21 停用,旧串不能再调(platform.xiaomimimo.com)。pro $0.435/$0.87。
        "name": "mimo",
        "env_key": "MIMO_API_KEY",
        "base_url": "https://api.xiaomimimo.com/v1",
        "models": ["mimo-v2.6-pro", "mimo-v2.6-flash"],
        "default_model": "mimo-v2.6-pro",
        "cost_in": 0.000435,
        "cost_out": 0.00087,
        "extra": {"multimodal": True},
    },
    {
        # kimi-k3.1-pro 1M 上下文,$2/$10;k3 是上一代旗舰($3/$15)(platform.kimi.com/docs/models)。
        "name": "moonshot",
        "env_key": "MOONSHOT_API_KEY",
        "base_url": "https://api.moonshot.cn/v1",
        "models": ["kimi-k3.1-pro", "kimi-k3"],
        "default_model": "kimi-k3.1-pro",
        "cost_in": 0.002,
        "cost_out": 0.010,
        "extra": {"multimodal": True},
    },
    {
        # 官方 2026-09-27 起停止维护 Sonar 的 chat/completions:普通和流式请求仍受理(官方在服务端转成
        # 新的 Agent API),异步的不再受理。换到 Agent API 是另一套请求形状,这里没有做。
        "name": "perplexity",
        "env_key": "PERPLEXITY_API_KEY",
        # SONAR_API_KEY 是面板公开的别名,"已配置"角标本就认它;缺了这行会导致
        # 面板亮绿标而路由器不读 → 密钥静默失效(见 tests/test_panel_api_key_routing.py)
        "alt_env": ["SONAR_API_KEY"],
        "base_url": "https://api.perplexity.ai",
        "models": ["sonar-pro", "sonar-deep-research", "sonar-reasoning-pro", "sonar"],
        "default_model": "sonar-pro",
        "cost_in": 0.003,
        "cost_out": 0.015,
        "extra": {"supports_tools": False},
    },
    {
        # llama-3.3-70b-versatile 2026-08-16 停用,官方指定由 gpt-oss-120b 接替(console.groq.com/docs/deprecations)。
        "name": "groq",
        "env_key": "GROQ_API_KEY",
        "base_url": "https://api.groq.com/openai/v1",
        "models": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
        "default_model": "openai/gpt-oss-120b",
        "cost_in": 0.00033,
        "cost_out": 0.00071,
        "extra": {"supports_tools": True},
    },
    {
        # OpenRouter:OpenAI 兼容的聚合器,"openrouter/auto" 让其自选底层模型。
        # cost 0 为占位——真实成本随所选底层模型浮动,由计费层回填。
        "name": "openrouter",
        "env_key": "OPENROUTER_API_KEY",
        "base_url": "https://openrouter.ai/api/v1",
        "models": ["openrouter/auto"],
        "default_model": "openrouter/auto",
        "cost_in": 0.0,
        "cost_out": 0.0,
        # extra 会被 **unpack 进 ProviderConfig,只能用其合法字段;聚合器语义用
        # source_type="api" 即可(无 aggregator 字段,误用会让整个路由器构造崩溃)。
        "extra": {"supports_tools": True},
    },
]


# ---------------------------------------------------------------------------
# 型号级怪癖:同一家 provider 里,某个型号跟别的不一样
# ---------------------------------------------------------------------------
#: **「这个型号和别的不一样」的唯一权威表。**
#:
#: 上面那张 registry 是 provider 级的:一家一套 base_url、一套协议、一个
#: supports_tools。但上游偶尔会放出**跟同门师兄弟不一样**的型号,provider 级的
#: 字段表达不了。
#:
#: 不把这些散在适配器里用 ``if model == ...`` 写:那样第二个怪癖会写在第二个地方,
#: 第三个写在第三个地方,然后就没人说得清"到底哪些型号有特殊处理"。
#:
#: 字段:
#:   omit_params   —— 发请求时**必须不带**的字段。带了上游直接拒。
#:   needs_responses_for_tools
#:                 —— 带工具时必须走 Responses 传输,chat/completions 上它的工具不工作。
#:                    传输的选择在 _pick_adapter() 里,判据在这。
#:   thinks        —— 思考关不掉,而且思考也算在输出上限里。上限给小了,想完就没有额度作答,回来一段空话。
#:   replay_reasoning
#:                 —— 用过工具之后,模型的思考要原样带回去,缺了上游回 400。
#:                    "all" 每条助手消息都要;"tools" 只有带工具的那几条要;"if_any" 建议带,没有也行。
#:   max_tokens_field —— 输出上限在 chat/completions 上叫别的名字。
#:   why           —— 出处与原因。没有它,过两年没人知道这条还成不成立。
_CLAUDE = {
    "omit_params": ("temperature", "top_p", "top_k"),
    "thinks": True,
    "why": "platform.claude.com 各型号迁移说明:采样参数传非默认值 400;思考常开,不能关",
}
_GPT = {
    "omit_params": ("temperature", "top_p", "logprobs"),
    "max_tokens_field": "max_completion_tokens",
    "thinks": True,
    "why": "developers.openai.com:推理型号不收 temperature/top_p/logprobs;max_tokens 已弃用、推理型号不认",
}
_GPT6 = {
    **_GPT,
    "needs_responses_for_tools": True,
    "why": _GPT["why"] + ";GPT-6 系的工具调用要走 Responses(各型号页、guides/function-calling)",
}
_KIMI = {
    "omit_params": ("temperature", "top_p"),
    "thinks": True,
    "replay_reasoning": "tools",
    "why": "platform.kimi.com/docs/api/models-overview:temperature 固定,传别的值报错;reasoning_content 要原样带回",
}
_DEEPSEEK = {
    "thinks": True,
    "replay_reasoning": "all",
    "why": "api-docs.deepseek.com/guides/thinking_mode:请求带工具时,历史里的 reasoning_content 不带回就 400",
}
_THINKS = {"thinks": True, "replay_reasoning": "if_any", "why": "官方文档:思考常开,建议把 reasoning_content 带回"}
MODEL_QUIRKS: Dict[str, Dict[str, Any]] = {
    # 按前缀匹配:"claude-opus-5" 盖住 5 代的全部小版本,自己接的中转站上的旧串也一样
    **{f"claude-{m}": _CLAUDE for m in ("fable-5", "opus-5", "sonnet-5", "haiku-5", "opus-4-8", "opus-4-7")},
    **{f"gpt-{m}": _GPT6 for m in ("6", "6.1", "6.2", "6.3")},
    **{f"gpt-{m}": _GPT for m in ("5.6", "5.5", "5.4", "5.3")},
    "kimi-k3.1-pro": _KIMI,
    "kimi-k3": _KIMI,
    "deepseek-flash": _DEEPSEEK,
    "deepseek-v4-pro": _DEEPSEEK,
    "glm-5.4": _THINKS,
    "glm-5.3": _THINKS,
    "mimo-v2.6": _THINKS,
}


def registry_entry(provider: str) -> Dict[str, Any]:
    """登记表里这一家的那条;没有登记的给空字典。"""
    return next((e for e in PROVIDER_REGISTRY if e["name"] == provider), {})


def default_model(provider: str) -> str:
    """这一家现在的默认型号。别处要一个型号名时来这里拿,不要自己写死一个 —— 写死的那个会过期。"""
    return str(registry_entry(provider).get("default_model", ""))


def quirks_for(model: str) -> Dict[str, Any]:
    """这个型号有没有特殊处理。没有就返回空字典。

    按**前缀**匹配:上游常在正式串后面挂日期快照(``gpt-6-astra-2026-09-01``),
    精确匹配会让快照串悄悄绕过怪癖处理 —— 而那正是"看起来接上了,其实没有"。
    """
    name = (model or "").strip()
    for key, quirks in MODEL_QUIRKS.items():
        if name == key or name.startswith(key + "-"):
            return quirks
    return {}


def speaks_responses(provider: str) -> bool:
    """这家**是不是核实过讲 Responses**。registry 是唯一权威,这里只是读它。

    存在的理由是别处不要再写一遍 ``next(p for p in PROVIDER_REGISTRY ...)``:
    同一个判断写第二遍,两处就会在某次改动后各说各话。

    没登记过的名字(用户自己加的端点、本地槽位)一律返回 ``False`` —— 那些的
    协议由 ``core/user_providers.py`` 的 ``protocol`` 字段各自说了算,不归这里管。
    """
    name = (provider or "").strip().lower()
    for entry in PROVIDER_REGISTRY:
        if entry.get("name") == name:
            return bool(entry.get("supports_responses"))
    return False
