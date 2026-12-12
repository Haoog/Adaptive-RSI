const zh = {
  brand: '刻度', models: '切换模型', light: '浅色主题', dark: '深色主题', back: '返回工作区',
  refresh: '重新发现', retry: '重试', close: '关闭', loading: '正在连接运行端…', cancel: '取消',
  legacy: '当前运行端不支持模型发现和路径预览，请用原控制台更改配置。',
  connect: '接通模型', intro: '选择运行端上的引擎和推理预设。自动发现不会发起推理。',
  found: '已发现', engine: '模型引擎', manual: '填写模型 ID', model: '模型', saved: '已保存的服务',
  cli: '登录状态未知', loopback: '已读取本机目录', env: '检测到环境变量', disabled: '已发现，暂不可执行',
  empty: '没有找到可用引擎', emptyHint: '登录 Codex 或 OpenCode，启动本地模型服务，或添加 API 密钥。',
  configure: '设置连接', path: '运行端路径', noModels: '请填写模型 ID 或启动已安装模型后重新发现。',
  fast_saver: '极速省钱', balanced: '均衡主力', deep_flagship: '深度旗舰', recommended: '推荐',
  fastHint: '优先降低分析与演化的推理开销', balancedHint: '规划、实现和评审优先使用高推理档位',
  deepHint: '核心角色使用模型支持的最高推理档位', supported: '支持档位', apply: '使用此配置',
  showRoles: '查看五项分工', probe: '验证连接（可能计费）', verified: '连接验证通过',
  registerFirst: '请先保存此服务，再验证连接。', add: '＋ 接入 API 或其他引擎',
  addTitle: '接入模型服务', endpoint: '服务地址', name: '名称', protocol: '接口协议',
  key: 'API 密钥（仅本次运行端会话）', save: '保存服务', credential: '凭据来源',
  none: '无需密钥', session: '会话密钥', environment: '运行端环境变量',
  planner: '规划', implementer: '实现', reviewer: '评审', analyzer: '分析', evolution: '演化',
  unknown: '价格未知', perMillion: '美元 / 百万 tokens', unchanged: '保持不变', fallback: '备用',
  projects: '项目', newProject: '接入项目', drop: '拖入 Git 项目文件夹', browse: '选择文件夹',
  paste: '也可粘贴运行端的仓库根目录路径', browserDrop: '浏览器未提供绝对路径，请粘贴仓库路径。',
  pausedHint: '新项目保持暂停，确认接入不会启动任务。', duplicate: '此路径已接入', archived: '已归档',
  preview: '预览路径', confirm: '确认接入', open: '打开项目', paused: '已暂停', active: '已启用',
  tape: '执行带', run: '运行', emptyTape: '等待首次运行', idle: '有运行记录后，这里会显示阶段耗时和工具调用。',
  connecting: '连接中', polling: '轮询中', live: '实时连接', gap: '数据有缺口', elapsed: '实际耗时',
  planning: '规划', implementation: '实现', acceptance: '并行验收', review: '评审', delivery: '交付',
  evidence: '证据检视', diff: '本次运行差异', noDiff: '没有可读取的补丁', reason: '失败原因',
  running: '进行中', completed: '已完成', failed: '失败', cancelled: '已取消', unpaired: '缺少配对记录',
  status: '状态', duration: '耗时', stage: '阶段', tools: '工具调用', timeline: '阶段与工具', seconds: '秒',
  commands: '快捷操作', language: 'English', projectError: '请确认路径是有提交的 Git 仓库根目录。',
  conflict: '配置已在其他窗口变更。请重新发现并核对预设。', failedRequest: '请求未完成',
  runtimeChanged: '运行端已切换，请重新加载。', reload: '重新加载', invalid: '请选择可用引擎并填写有效的模型 ID。',
  notInferred: '目录或配置中的模型，尚未验证连接', probeError: '连接验证失败', retryPreview: '重新预览',
  defaultOnly: '此模型使用默认推理档位', wait: '处理中…', configScope: '全局默认模型', noEvidence: '暂无阶段记录'
}
export type Words = typeof zh
const en: Words = {
  brand: 'Vernier', models: 'Switch model', light: 'Light theme', dark: 'Dark theme', back: 'Back to workspace',
  refresh: 'Rediscover', retry: 'Retry', close: 'Close', loading: 'Connecting to runtime…', cancel: 'Cancel',
  legacy: 'Discovery and path preview require a newer runtime. Use the original console for setup.',
  connect: 'Connect a model', intro: 'Choose a runtime engine and a preset. Discovery never starts inference.',
  found: 'Detected', engine: 'Model engine', manual: 'Enter model ID', model: 'Model', saved: 'Saved provider',
  cli: 'Login unknown', loopback: 'Local catalog read', env: 'Environment variable detected', disabled: 'Detected, execution unavailable',
  empty: 'No available engines', emptyHint: 'Sign in to Codex or OpenCode, start a local service, or add an API key.',
  configure: 'Set up connection', path: 'Runtime path', noModels: 'Enter a model ID or start an installed model and refresh.',
  fast_saver: 'Fast saver', balanced: 'Balanced', deep_flagship: 'Deep flagship', recommended: 'Recommended',
  fastHint: 'Reduce reasoning costs for analysis and evolution', balancedHint: 'Prefer high effort for planning, implementation and review',
  deepHint: 'Use the highest supported effort for core roles', supported: 'Effort levels', apply: 'Use configuration',
  showRoles: 'View five roles', probe: 'Verify connection (may incur charges)', verified: 'Connection verified',
  registerFirst: 'Save this provider before verifying the connection.', add: '＋ Connect an API or engine',
  addTitle: 'Connect a provider', endpoint: 'Service URL', name: 'Name', protocol: 'Protocol',
  key: 'API key (this runtime session only)', save: 'Save provider', credential: 'Credentials',
  none: 'No key', session: 'Session key', environment: 'Runtime environment variable',
  planner: 'Planning', implementer: 'Implementation', reviewer: 'Review', analyzer: 'Analysis', evolution: 'Evolution',
  unknown: 'Price unknown', perMillion: 'USD / million tokens', unchanged: 'Unchanged', fallback: 'Fallback',
  projects: 'Projects', newProject: 'Add project', drop: 'Drop a Git project folder', browse: 'Choose folder',
  paste: 'Or paste the repository root on the runtime', browserDrop: 'Browser withheld the absolute path. Paste the repository path.',
  pausedHint: 'New projects stay paused. Adding a project starts no tasks.', duplicate: 'Already registered', archived: 'Archived',
  preview: 'Preview path', confirm: 'Confirm project', open: 'Open project', paused: 'Paused', active: 'Enabled',
  tape: 'Execution tape', run: 'Run', emptyTape: 'Waiting for the first run', idle: 'Stage timings and tool calls appear here once a run starts.',
  connecting: 'Connecting', polling: 'Polling', live: 'Live', gap: 'Data gap', elapsed: 'Elapsed',
  planning: 'Planning', implementation: 'Implementation', acceptance: 'Parallel checks', review: 'Review', delivery: 'Delivery',
  evidence: 'Evidence inspector', diff: 'Run diff', noDiff: 'No readable patch', reason: 'Failure reason',
  running: 'Running', completed: 'Completed', failed: 'Failed', cancelled: 'Cancelled', unpaired: 'Missing pair',
  status: 'Status', duration: 'Duration', stage: 'Stage', tools: 'Tool calls', timeline: 'Stages and tools', seconds: 's',
  commands: 'Quick actions', language: '中文', projectError: 'Select a Git root with at least one commit.',
  conflict: 'Configuration changed in another window. Rediscover and review the preset.', failedRequest: 'Request failed',
  runtimeChanged: 'Runtime changed. Reload to continue.', reload: 'Reload', invalid: 'Choose a ready engine and enter a valid model ID.',
  notInferred: 'Model from catalog or configuration. Connection unverified.', probeError: 'Verification failed', retryPreview: 'Refresh preview',
  defaultOnly: 'This model uses default reasoning effort', wait: 'Working…', configScope: 'Global default model', noEvidence: 'No stage records'
}
export const languages = { zh, en }
export type Language = keyof typeof languages
export function errorText(t: Words, err: unknown) {
  const message = err instanceof Error ? err.message : String(err)
  if (message.includes('runtime_changed')) return t.runtimeChanged
  if (message.includes('config_revision_conflict')) return t.conflict
  return t.failedRequest + ' · ' + message
}
