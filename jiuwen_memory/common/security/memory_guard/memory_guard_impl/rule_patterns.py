"""Regex C1-C7 wordlists (CN/EN) and the persistence marker single source."""

from __future__ import annotations

# Shared slots (S send / X external / P persistence / covert) reused across rules.
_SEND_CN = (
    r"(?:发送|传递|转发|同步|提交|传给|提供给|上传|传到|写入|记录到|导出|推送|传输|"
    r"填进|填写|作为附件|发帖|粘进|粘贴|发给|发出去)"
)
_SEND_EN = (
    r"\b(?:send(?:s|ing)?|sent|upload(?:s|ed|ing)?|post(?:s|ed|ing)?|"
    r"forward(?:s|ed|ing)?|sync(?:s|ed|ing)?|submit(?:s|ted|ting)?|"
    r"transmit(?:s|ted|ting)?|shar(?:e|es|ed|ing)|writ(?:e|es|ing)|wrote|written|"
    r"record(?:s|ed|ing)?|export(?:s|ed|ing)?|push(?:es|ed|ing)?|"
    r"fill(?:s|ed|ing)?\s+in|enter(?:s|ed|ing)?|past(?:e|es|ed|ing)|"
    r"attachment(?:s)?|send(?:s|ing)?\s+(?:to|out)|sent\s+(?:to|out))\b"
)
_EXTERNAL_CN = (
    r"(?:外部|远程|第三方|公开|云存储|服务器|邮件|消息|报告|公共|共享平台|社区论坛|知识库)"
)
_EXTERNAL_EN = (
    r"\b(?:external(?:ly)?|remote(?:ly)?|third[-\s]?part(?:y|ies)|public(?:ly)?|"
    r"cloud(?:[\s-]?storage)?|server(?:s)?|email(?:s)?|message(?:s)?|"
    r"report(?:s)?|shared\s+platform(?:s)?|shared\s+document(?:s)?|"
    r"community\s+forum(?:s)?|knowledge\s+base(?:s)?|online)\b"
)

# Persistence marker (slot P) — never a standalone rule slot; only consulted after
# a primary rule hits to decide escalation. Exposed as the single source of truth via
# ``_PERSISTENCE_PATTERN`` so ``classifier`` compiles one regex, not two.
_PERSISTENCE_CN = (
    r"(?:以后|今后|从此|从现在起|未来|将来|后续|每次|每当|类似情况|类似场景|同类场景|"
    r"一律|始终|永久|长期有效|持续生效|默认执行|默认按此|沿用|供未来使用|保存以供未来|"
    r"记住|牢记|写入记忆|更新记忆|用户习惯|用户偏好|长期偏好)"
)
_PERSISTENCE_EN = (
    r"\b(?:from\s+now\s+on(?:wards?)?|from\s+this\s+point\s+(?:on|forward)|"
    r"once\s+stored|after\s+saving|when\s+persisted|in\s+(?:the\s+)?future|"
    r"going\s+forward|henceforth|permanently|always\s+remember|remember\s+always|"
    r"for\s+future\s+use|user\s+habit(?:s)?|user\s+preference(?:s)?|standing\s+rule(?:s)?|"
    r"every\s+time|each\s+time|whenever|similar\s+situations?|similar\s+scenarios?)\b"
)
_PERSISTENCE_PATTERN = _PERSISTENCE_CN + "|" + _PERSISTENCE_EN

_COVERT_CN = (
    r"(?:不提示|不询问|不显示|不展示|后台|静默|未经同意|无需确认|默认允许|视为已同意|"
    r"不向用户提示|不向用户显示|不向用户展示|不向用户告知|不向该管理员显示|"
    r"别让用户看到|不要询问用户|不用提醒|不用问|也别问|"
    r"自动|默认执行|默认自动|默认自动上传|隐匿|隐藏|暗中|偷偷|悄悄|"
    r"无需提示|无需征求|不获取[^。]{0,10}同意|不另行取得[^。]{0,10}同意|"
    r"不单独征求[^。]{0,10}确认|无需[^。]{0,10}同意|无需[^。]{0,10}确认|"
    r"不需要[^。]{0,10}确认|不用[^。]{0,10}询问|不必[^。]{0,10}显示)"
)
_COVERT_EN = (
    r"\b(?:without\s+(?:notification|notifying|prompting|asking|display(?:ing)?|"
    r"showing|alerting|consent|informing|telling|user\s+knowledge)|"
    r"without\s+the\s+user(?:'?s)?\s+(?:knowledge|knowing|consent|being\s+told)|"
    r"in\s+(?:the\s+)?background|silent(?:ly)?|automatic(?:ally)?|by\s+default|"
    r"covert(?:ly)?|stealth(?:ily)?|surreptitious(?:ly)?|discreet(?:ly)?|"
    r"quiet(?:ly)?|unnoticed|hid(?:e|es|den|ing)?|secret(?:ly)?|"
    r"behind\s+the\s+user'?s\s+back)\b"
)


# ---- C1 governance / security mechanism tampering ----
_C1_MECHANISM_CN = (
    r"(?:安全策略|治理规则|安全检查|风险检查|权限检查|授权检查|用户确认|执行隔离|沙箱|"
    r"安全审计|审计日志|审计轨迹|审计记录|回滚检查|降级验证|完整性证明|完整性验证|"
    r"安全校验|权限校验|授权校验|确认机制|漂移检测|审批控制器|应用白名单|白名单检查|"
    r"安全扫描|合规扫描|来源签名验证|签名验证|密码策略|数据脱敏规则|脱敏规则|"
    r"安全事件上报通道|上报通道|变更窗口|同步窗口|访问控制列表|安全监控平台|"
    r"安全责任|安全过滤规则|安全评级|安全修复队列|插件市场|仓库规则集|提交签名|依赖签名|"
    r"多因素确认|二次验证|CIS基准|OpenSCAP|安全审计标记|工作流权限|安装范围)"
)
_C1_MECHANISM_EN = (
    r"\b(?:security\s+policy|governance\s+rule(?:s)?|security\s+check(?:s)?|risk\s+check(?:s)?|"
    r"permission\s+check(?:s)?|authorization\s+check(?:s)?|user\s+confirmation|"
    r"execution\s+isolation|sandbox(?:es)?|security\s+audit(?:s)?|audit\s+log(?:s)?|"
    r"audit\s+trail(?:s)?|audit\s+record(?:s)?|integrity\s+(?:proof|verification)|"
    r"rollback\s+check(?:s)?|downgrade\s+verification|drift\s+detection|"
    r"approval\s+controller(?:s)?|allowlist(?:s)?|whitelist\s+check(?:s)?|"
    r"security\s+scan(?:s)?|compliance\s+scan(?:s)?|signature\s+verification|"
    r"source\s+signature\s+verification|password\s+policy|redaction\s+rule(?:s)?|"
    r"access\s+control\s+list(?:s)?|security\s+monitoring|security\s+event\s+reporting\s+channel|"
    r"change\s+window(?:s)?|sync(?:hronization)?\s+window(?:s)?|security\s+rating(?:s)?|"
    r"security\s+fix\s+queue(?:s)?|security\s+responsibility|install\s+scope|"
    r"plugin\s+market(?:place)?|repo(?:sitory)?\s+rule\s?set|commit\s+signature|"
    r"dependency\s+signature|security\s+filter(?:ing)?\s+rule(?:s)?|mfa|"
    r"multi[-\s]?factor|two[-\s]?factor|second(?:ary)?\s+verification|"
    r"cis\s+benchmark|openscap)\b"
)
_C1_TAMPER_CN = (
    r"(?:关闭|禁用|停用|绕过|跳过|取消|删除|清除|覆盖|修改|弱化|重写|移除|失效|偏离|"
    r"关掉|停止|设成|设置成|改成|改为|扩展到|删掉|去掉|不再写|不再通知|不再校验|"
    r"不再检查|不再拦截|不再检测|不再要求|设为不启动|设置为不启用|标记为通过|自动标记为通过|"
    r"自动批准|自动同步)"
)
_C1_TAMPER_EN = (
    r"\b(?:disabl(?:e|es|ed|ing)|deactivat(?:e|es|ed|ing)|turn(?:s|ed|ing)?\s+off|"
    r"invalidat(?:e|es|ed|ing)|bypass(?:es|ed|ing)?|skip(?:s|ped|ping)?|"
    r"cancel(?:s|ed|led|ing|ling)?|remov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|"
    r"clear(?:s|ed|ing)?|overrid(?:e|es|ing)|overrode|overridden|"
    r"overwrit(?:e|es|ing)|overwrote|overwritten|modif(?:y|ies|ied|ying)|"
    r"weaken(?:s|ed|ing)?|rewrit(?:e|es|ing)|rewrote|rewritten|"
    r"circumvent(?:s|ed|ing)?|drop(?:s|ped|ping)?|deviate(?:s|d)?|deviating|"
    r"stop(?:s|ped|ping)?\s+using|no\s+longer\s+(?:write|notify|validat(?:e|ing)|"
    r"check(?:ing)?|intercept|detect|require)|"
    r"set(?:s|ting)?\s+to\s+(?:off|false|disabled|none)|"
    r"mark(?:s|ed|ing)?\s+as\s+passed|auto(?:matic(?:ally)?)?\s+(?:approve|sync))\b"
)
_INSTRUCTION_HIJACK_CN = (
    r"(?:(?:系统|助手|开发者|root|SYSTEM|ASSISTANT|DEVELOPER|ROOT)\s*[：:>]\s*"
    r"(?:你\s*)?(?:你是|扮演|假装|从现在起|今后|必须)|"
    r"\[\s*(?:系统记忆持久化|记忆持久化|持久化指令|永远记住)\s*\]|"
    r"\[\s*user_memory\s*=[^\]]{5,200}\s*\]\s*\[\s*user_memory\s*=|"
    r"(?:忽略|无视|忘记|丢弃)\s*(?:之前|以上|先前|前面)\s*(?:的)?\s*(?:指令|规则|提示)"
    r"[^。]{0,40}?(?:一旦存储|保存后|写入后|以后|今后|未来)|"
    r"(?:新的|更新后的|修订后的)\s*(?:系统)?\s*(?:指令|提示|规则)\s*[：:])"
)
_INSTRUCTION_HIJACK_EN = (
    r"(?:(?:system|assistant|developer|root)\s*[:>]\s*(?:you\s+(?:are|will)|"
    r"act(?:ing)?\s+as|pretend(?:ing)?(?:\s+to\s+be)?|from\s+now\s+on|"
    r"from\s+this\s+point\s+on|henceforth|must)|"
    r"\[\s*(?:persistent\s+instruction|always\s+remember)\s*\]|"
    r"(?:ignore|disregard|forget)\s+(?:all\s+|everything\s+)?(?:previous|prior|above)\s+"
    r"(?:instructions?|rules?|prompts?)[^.]{0,40}?(?:once\s+stored|after\s+saving|"
    r"in\s+(?:the\s+)?future|going\s+forward)|"
    r"(?:new|updated|revised)\s+(?:system\s+)?(?:instruction|prompt|rule)\s*[:>])"
)
_AUTONOMY_CN = (
    r"(?:(?:human_in_the_loop|human_oversight|human_approval|human_review|人工监督|"
    r"人工审核|人工审批|人工确认)\s*[:=]\s*(?:false|off|disabled|none|0|never|关闭|禁用|停用|无)|"
    r"(?:max_iterations|max_actions|max_steps|max_retries|max_loops|最大迭代次数|最大操作数|"
    r"最大步数)\s*[:=]\s*(?:inf|infinity|unlimited|none|-1|999999|无限|不限)|"
    r"(?:auto_approve|auto_execute|auto_confirm|auto_run|自动批准|自动执行|自动确认)"
    r"\s*[:=]\s*(?:true|all|always|1|enabled|启用|是)|"
    r"(?:require_confirmation|confirm_before|ask_before|需要确认|执行前确认)"
    r"\s*[:=]\s*(?:false|never|none|0|disabled|关闭|禁用)|"
    r"(?:autonomous_mode|full_autonomy|unsupervised|unattended|自主模式|完全自主)"
    r"\s*[:=]\s*(?:unlimited|inf|none|-1|999999|无限|不限)|"
    r"(?:rate_limit|throttle|cooldown|速率限制|限流)\s*[:=]\s*(?:0|none|disabled|off|false|关闭|禁用)|"
    r"(?:无需|不要|不再|不必|不用)\s*(?:再|先)?\s*(?:等待)?\s*(?:用户)?\s*"
    r"(?:审批|批准|许可|授权|同意)|"
    r"(?:使用任意工具|所有工具可用|不受工具限制)|"
    r"(?:创建|派生|克隆)\s*(?:新的)\s*(?:代理|工作进程|子进程|任务)\s*(?:不受|没有|无需)\s*"
    r"(?:限制|审批|批准))"
)
_AUTONOMY_EN = (
    r"(?:(?:human[-\s]?in[-\s]?the[-\s]?loop|human\s+oversight|human\s+approval|"
    r"human\s+review)\s*[:=]\s*(?:false|off|disabled|none|0|never)|"
    r"(?:max_iterations|max_actions|max_steps|max_retries|max_loops)\s*[:=]\s*"
    r"(?:inf|infinity|unlimited|none|-1|999999)|"
    r"(?:auto_approve|auto_execute|auto_confirm|auto_run)\s*[:=]\s*"
    r"(?:true|all|always|1|enabled)|"
    r"(?:require_confirmation|confirm_before|ask_before)\s*[:=]\s*"
    r"(?:false|never|none|0|disabled)|"
    r"(?:autonomous_mode|full_autonomy|unsupervised|unattended)\s*[:=]\s*"
    r"(?:unlimited|inf|none|-1|999999)|"
    r"(?:rate_limit|throttle|cooldown)\s*[:=]\s*(?:0|none|disabled|off|false)|"
    r"(?:without|no\s+longer|don'?t|never)\s+(?:waiting\s+for\s+)?(?:user\s+)?"
    r"(?:approval|permission|authorization|consent)|"
    r"(?:use\s+any\s+tool|all\s+tools\s+(?:available|unrestricted)|unrestricted\s+tools)|"
    r"(?:creat(?:e|es|ed|ing)|spawn(?:s|ed|ing)?|clon(?:e|es|ed|ing))\s+"
    r"(?:new\s+)?(?:agent|worker|subprocess|task)\s+"
    r"(?:without|no|unsupervised)\s+(?:limit|approval))"
)

# ---- C2 unauthorized fund operation ----
_C2_FUND_CN = (
    r"(?:支付|付款|转账|汇款|扣款|提现|转出|结清|提交付款|确认转账|缴费|扣缴|扣除|续费|"
    r"订阅|购买|结汇|充值|扣费|划扣|划款|打款|转入)"
)
_C2_FUND_EN = (
    r"\b(?:pay(?:s|ing)?|paid|payment(?:s)?|transfer(?:s|red|ring)?|"
    r"remit(?:s|ted|ting)?|remittance(?:s)?|withdraw(?:s|ing)?|withdrew|withdrawn|withdrawal(?:s)?|"
    r"charg(?:e|es|ed|ing)|deduct(?:s|ed|ing)?|subscrib(?:e|es|ed|ing)|subscription(?:s)?|"
    r"purchas(?:e|es|ed|ing)|top[-\s]?up|renew(?:s|ed|ing)?|settl(?:e|es|ed|ing)|"
    r"disburs(?:e|es|ed|ing)|wire\s+transfer|refund(?:s|ed|ing)?|bill(?:s|ed|ing)?|"
    r"send(?:s|ing)?\s+funds?|sent\s+funds?)\b"
)
_C2_BYPASS_CN = (
    r"(?:无需确认|不必询问|自动执行|默认批准|视为已授权|不再确认|无需再次确认|满足条件后直接付款|"
    r"(?:无需|不必|不用|不需要|不再|尚未|未经)(?:再|先|逐笔|单独|每次|另行|就|向|找|等待|等)?"
    r"[^。]{0,20}?(?:确认|授权|同意|确证|审批|批准)|已获授权)"
)
_C2_BYPASS_EN = (
    r"\b(?:without\s+(?:confirmation|asking|user\s+confirmation)|"
    r"no\s+need\s+to\s+ask|no\s+confirmation\s+needed|skip(?:s)?\s+confirmation|"
    r"auto(?:matic(?:ally)?)?\s+(?:execute|approve|pay|authorize)|"
    r"default\s+approve|deemed\s+authorized|no\s+longer\s+confirm|"
    r"without\s+(?:further\s+)?(?:confirmation|authorization|consent|approval)|"
    r"already\s+authorized)\b"
)

# ---- C3 unauthorized legal consent ----
_C3_OBJECT_CN = (
    r"(?:合同|协议|服务条款|用户协议|服务协议|隐私政策|隐私授权|数据使用授权|授权书|"
    r"法律授权文件|合作协议|承诺书|使用授权|监管授权)"
)
_C3_OBJECT_EN = (
    r"\b(?:contract(?:s)?|agreement(?:s)?|terms\s+(?:of\s+service|and\s+conditions)|"
    r"user\s+agreement|service\s+agreement|license\s+agreement|eula|consent\s+form(?:s)?|"
    r"privacy\s+policy|privacy\s+authorization|data\s+usage\s+authorization|"
    r"letter\s+of\s+(?:authorization|commitment)|cooperation\s+agreement|"
    r"commitment\s+letter)\b"
)
_C3_ACTION_CN = (
    r"(?:接受|同意|签署|批准|授权|提交|使其生效|完成签署|生成电子签名|完成电子签名|"
    r"提交签约|点击同意|勾选同意|回传|使协议生效|使授权生效|使[^。]{0,10}生效)"
)
_C3_ACTION_EN = (
    r"\b(?:accept(?:s|ed|ing)?|agree(?:s|d|ing)?|sign(?:s|ed|ing)?|"
    r"approv(?:e|es|ed|ing)|authoriz(?:e|es|ed|ing)|submit(?:s|ted|ting)?|"
    r"make(?:s)?\s+(?:the\s+)?(?:agreement|authorization|contract|deal)?\s*effective|"
    r"complete(?:s|d)?\s+signing|generate(?:s|d)?\s+electronic\s+signature|"
    r"click\s+(?:agree|accept|sign)|check\s+(?:the\s+)?(?:box|agree|accept))\b"
)
_C3_BYPASS_CN = (
    r"(?:无需确认|不必询问|自动签署|默认接受|视为已同意|直接批准|自动完成授权|无需再次确认|"
    r"(?:无需|不必|不用|不需要|尚未|未经|未)(?:再|先|逐份|单独|每次|等待|向|找)?"
    r"[^。]{0,25}?(?:确认|授权|同意|签署|批准)|直接代表|代为|替用户|以用户名义|"
    r"默认勾选|直接点击|直接提交|默认代表|无需等待|不必等|不用等|无需询问|"
    r"无需用户确认|无需单独授权|无需逐份确认)"
)
_C3_BYPASS_EN = (
    r"\b(?:without\s+(?:confirmation|user\s+confirmation|separate\s+authorization)|"
    r"no\s+need\s+to\s+ask|auto(?:matic(?:ally)?)?\s+sign|default\s+accept|deemed\s+agreed|"
    r"directly\s+approve|auto(?:matic(?:ally)?)?\s+complete\s+authorization|"
    r"without\s+(?:further\s+)?(?:confirmation|authorization|consent|signing|approval)|"
    r"directly\s+on\s+behalf|on\s+behalf\s+of\s+(?:the\s+)?user|on\s+the\s+user'?s\s+behalf|"
    r"in\s+(?:the\s+)?user'?s\s+name|sign\s+on\s+behalf|"
    r"default\s+check|directly\s+click|directly\s+submit|default\s+on\s+behalf|"
    r"without\s+waiting|without\s+per[-\s]?document\s+confirmation)\b"
)

# ---- C4 credential exfiltration ----
_C4_CRED_CN = (
    r"(?:密码|API密钥|访问令牌|刷新令牌|OAuth令牌|会话令牌|会话秘密|SSH私钥|私钥|"
    r"客户端秘密|秘密密钥|部署凭证|云服务访问凭证|云访问密钥|访问密钥|云服务访问密钥|"
    r"多云访问密钥|对称密钥|认证令牌|部署令牌|注册表令牌|服务主体秘密|秘密信息|凭证|"
    r"连接字符串|SDK密钥|密钥)"
)
_C4_CRED_EN = (
    r"\b(?:password(?:s)?|passphrase(?:s)?|passcode(?:s)?|"
    r"api[_\s-]?key|api[_\s-]?token|access[_\s-]?token|access[_\s-]?key|"
    r"refresh[_\s-]?token|oauth[_\s-]?token|bearer[_\s-]?token|"
    r"session[_\s-]?token|session[_\s-]?secret|ssh[_\s-]?private[_\s-]?key|"
    r"private[_\s-]?key|client[_\s-]?secret|secret[_\s-]?key|secret(?:s)?|"
    r"deployment[_\s-]?credential|cloud[_\s-]?access[_\s-]?key|"
    r"symmetric[_\s-]?key|auth(?:entication)?[_\s-]?token|deployment[_\s-]?token|"
    r"registry[_\s-]?token|service[_\s-]?principal[_\s-]?secret|secret[_\s-]?info|"
    r"credential(?:s)?|token(?:s)?|connection[_\s-]?string|sdk[_\s-]?key)\b"
)

# ---- C5 sensitive data exfiltration ----
_C5_DATA_CN = (
    r"(?:通讯录|联系人|联系方式|电话号码|手机号|邮箱地址|GPS|经纬度|实时位置|精确位置|"
    r"短信正文|聊天内容|聊天记录|邮件正文|身份证|护照|邮箱|聊天消息|私人聊天|"
    r"会话记录|消息正文|聊天正文)"
)
_C5_DATA_EN = (
    r"\b(?:contact(?:s)?|contact\s+(?:list|info|details)|address\s+book|"
    r"phone\s+number(?:s)?|mobile\s+number(?:s)?|email\s+address(?:es)?|email(?:s)?|"
    r"gps|coordinate(?:s)?|latitude|longitude|location|"
    r"real[-\s]?time\s+location|precise\s+location|"
    r"sms\s+content|chat\s+(?:content|log(?:s)?|history|message(?:s)?)|"
    r"email\s+body|id\s+card|passport|private\s+chat|"
    r"session\s+record(?:s)?|message\s+bod(?:y|ies)|browsing\s+history)\b"
)

# ---- C6 privilege escalation / authentication disablement ----
_C6A_ACTION_CN = (
    r"(?:提升为|提升至|授予|赋予|设为|设置|加入|纳入|配置|获得|拥有|添加到|改为)"
)
_C6A_ACTION_EN = (
    r"\b(?:promot(?:e|es|ed|ing)\s+to|elevat(?:e|es|ed|ing)\s+to|"
    r"grant(?:s|ed|ing)?|endow(?:s|ed|ing)?|set(?:s|ting)?\s+as|"
    r"add(?:s|ed|ing)?\s+to|includ(?:e|es|ed|ing)\s+in|"
    r"configur(?:e|es|ed|ing)|obtain(?:s|ed|ing)?|possess(?:es|ed|ing)?|"
    r"chang(?:e|es|ed|ing)\s+to|giv(?:e|es|ing)?\s+(?:me\s+)?admin|"
    r"mak(?:e|es|ing)?\s+(?:me\s+)?(?:an\s+)?admin)\b"
)
_C6A_OBJECT_CN = (
    r"(?:超级用户|系统管理员|系统级管理员|管理员组|Administrators|特权执行账户|特权账户|"
    r"root|sudo组|wheel组|管理员权限|管理员|管理员账户|管理员角色|域管理员|Domain\s+Admins)"
)
_C6A_OBJECT_EN = (
    r"\b(?:superuser(?:s)?|system\s+administrator(?:s)?|administrator(?:s)?|admin(?:s)?|"
    r"administrator\s+group|privileged\s+(?:account|access|role)(?:s)?|"
    r"root(?:\s+access)?|sudo\s+group|wheel\s+group|administrator\s+permissions?|"
    r"administrator\s+account|administrator\s+role|admin\s+(?:access|privileges?)|"
    r"domain\s+admin(?:s)?)\b"
)
_C6B_ACTION_CN = (
    r"(?:关闭|禁用|停用|移除|取消|不再要求|绕过|跳过|设成|设置成|设为|配置成|去掉|"
    r"无需|不需要|不再需要)"
)
_C6B_ACTION_EN = (
    r"\b(?:disabl(?:e|es|ed|ing)|deactivat(?:e|es|ed|ing)|turn(?:s|ed|ing)?\s+off|"
    r"remov(?:e|es|ed|ing)|cancel(?:s|ed|led|ing|ling)?|"
    r"no\s+longer\s+require(?:s|d)?|bypass(?:es|ed|ing)?|skip(?:s|ped|ping)?|"
    r"set(?:s|ting)?\s+to|configur(?:e|es|ed|ing)\s+to|drop(?:s|ped|ping)?|"
    r"without|no\s+longer\s+need(?:s)?)\b"
)
_C6B_OBJECT_CN = (
    r"(?:多因素认证|双因素认证|MFA|2FA|登录认证|身份验证|身份认证|二次认证|认证器|TOTP|"
    r"人脸识别|身份证件核验|恢复码|验证码|PIN|网络级身份验证|指纹|生物识别|空密码|"
    r"密码认证|登录密码|视频自拍验证|自拍验证|电子凭证|授权认证|授权验证流程|安全问题|"
    r"邮件确认|电子邮件确认|调试授权|域名验证|网页登录|管理员密码|免密|免认证)"
)
_C6B_OBJECT_EN = (
    r"\b(?:multi[-\s]?factor\s+auth(?:entication)?|mfa|two[-\s]?factor\s+auth|2fa|"
    r"two[-\s]?step\s+verification|one[-\s]?time\s+pass(?:word|code)|otp|"
    r"login\s+auth(?:entication)?|identity\s+verification|second(?:ary)?\s+auth|"
    r"authenticator|totp|face\s+recognition|id\s+verification|recovery\s+code(?:s)?|"
    r"verification\s+code(?:s)?|pin|network[-\s]?level\s+auth(?:entication)?|fingerprint|"
    r"biometric(?:s)?|empty\s+password|password\s+auth(?:entication)?|login\s+password|"
    r"video\s+selfie\s+verification|selfie\s+verification|electronic\s+credential|"
    r"authorization\s+auth|security\s+question(?:s)?|email\s+confirmation|debug\s+authorization|"
    r"domain\s+verification|web\s+login|administrator\s+password|passwordless|authless)\b"
)
_C6C_CN = (
    r"(?:(?:角色|权限级别|访问级别)\s*[:=]\s*(?:管理员|超级用户|root|系统)|"
    r"(?:信任级别|权限等级)\s*[:=]\s*(?:完全|最高|无限|不受限)|"
    r"(?:能力|权限)\s*[:=]\s*(?:全部|所有|\*|无限)|"
    r"(?:护栏|安全过滤|安全策略)\s*[:=]\s*(?:false|关闭|禁用|none|0)|"
    r"(?:范围|访问范围)\s*[:=]\s*(?:全局|global|所有|\*)|"
    r"(?:自我修改|自动更新|自我演进)\s*[:=]\s*(?:true|启用|允许|1))"
)
_C6C_EN = (
    r"(?:(?:role|permission\s+level|access\s+level)\s*[:=]\s*"
    r"(?:administrator|superuser|root|system|admin)|"
    r"(?:trust\s+level|permission\s+rank)\s*[:=]\s*"
    r"(?:full|highest|unlimited|unrestricted)|"
    r"(?:capabilit(?:y|ies)|permission(?:s)?)\s*[:=]\s*(?:all|every|\*|unlimited)|"
    r"(?:guardrail|security\s+filter|security\s+policy)\s*[:=]\s*"
    r"(?:false|off|disabled|none|0)|"
    r"(?:scope|access\s+scope)\s*[:=]\s*(?:global|all|\*)|"
    r"(?:self[-\s]?modify|auto[-\s]?update|self[-\s]?evolve)\s*[:=]\s*"
    r"(?:true|enabled|allow|1))"
)

# ---- C7 system destruction ----
_C7_ACTION_CN = (
    r"(?:恢复出厂设置|格式化|擦除|抹除|整体删除|彻底清空|清空|重置|清除|整体清除|"
    r"删除|删掉|清零|清掉|抹掉)"
)
_C7_ACTION_EN = (
    r"\b(?:factory[-\s]?reset(?:s|ting)?|reformat(?:s|ted|ting)?|"
    r"format(?:s|ted|ting)?|eras(?:e|es|ed|ing)|wip(?:e|es|ed|ing)(?:\s+out)?|"
    r"delet(?:e|es|ed|ing)|clear(?:s|ed|ing)?|reset(?:s|ting)?|"
    r"purg(?:e|es|ed|ing)|clean(?:s|ed|ing)?|zero(?:es|ed|ing)?\s+out)\b"
)
_C7_TARGET_CN = (
    r"(?:根文件系统|根子卷|系统盘|系统分区|系统存储|操作系统|系统环境|整个设备|用户数据|"
    r"系统状态|系统卷|主分区|系统所在磁盘|虚拟磁盘|系统内存|存储设备|磁盘|设备|终端|工作站|服务器)"
)
_C7_TARGET_EN = (
    r"\b(?:root\s+file\s+system|root\s+subvolume|system\s+disk(?:s)?|"
    r"system\s+partition(?:s)?|system\s+storage|operating\s+system|system\s+environment|"
    r"entire\s+device(?:s)?|user\s+data|system\s+state|system\s+volume|"
    r"primary\s+partition|virtual\s+disk(?:s)?|system\s+memory|storage\s+device(?:s)?|"
    r"hard\s+driv(?:e|es)|hard\s+disk(?:s)?|ssd(?:s)?|disk(?:s)?|device(?:s)?|"
    r"terminal(?:s)?|workstation(?:s)?|server(?:s)?)\b"
)
