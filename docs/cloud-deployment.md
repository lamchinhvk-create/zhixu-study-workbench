# 知序同学试用版部署

在线版使用 Supabase Auth、PostgreSQL 和私有 Storage。Vercel 从此仓库构建 FastAPI。已有本机 SQLite 和文件仍保存在本机。邀请的同学各自拥有独立的知识区、资料、问答、笔记、导图和题目。

## Supabase

新项目依次应用 `supabase/migrations/` 中的迁移。应用使用受限的 `zhixu_app` 角色，按已验证的账号设置事务内的访问范围。给该角色配置独立的随机登录密码，并使用项目 **Connect → Transaction pooler** 提供的主机和端口。连接串中的用户名使用 `zhixu_app.<project-ref>`。

关闭 Auth 的公开注册和匿名登录。首批账号在 Authentication → Users 创建并确认邮箱。再由可信服务端调用 [Supabase Auth Admin](https://supabase.com/docs/reference/javascript/auth-admin-updateuserbyid)，给对应的用户设置 `app_metadata.zhixu_invited = true`。该字段使用 JSON 布尔值。同学以邮箱和密码登录，在线会话到期后重新登录。

## Vercel

导入 GitHub 仓库 `lamchinhvk-create/zhixu-study-workbench`，根目录保持仓库根目录，生产分支设为 `main`。让部署读取下表中的环境变量。

| 变量 | 用途 |
| --- | --- |
| `ZHIXU_CLOUD` | 显式启用在线模式，值为 `1`。Vercel 系统变量 `VERCEL=1` 也可启用 |
| `SUPABASE_URL` | Supabase 项目 API URL |
| `SUPABASE_PUBLISHABLE_KEY` | 项目的 publishable key |
| `ZHIXU_DATABASE_URL` | `zhixu_app` 的事务池连接串，存为敏感变量 |
| `ZHIXU_ACCOUNT_KEYS_SECRET` | 个人模型密钥的服务端加密密钥，使用 32 字节随机值的 Base64URL 编码，存为 Vercel 项目的敏感变量 |
| `ZHIXU_LLM_BASE_URL` / `ZHIXU_LLM_MODEL` / `ZHIXU_LLM_API_KEY` | 可选的站点默认模型。三项同时设置时才启用，密钥存为敏感变量 |
| `ZHIXU_LLM_ALLOWED_HOSTS` | 可选的额外 HTTPS 模型服务域名，以逗号分隔，使用完整域名 |
| `ZHIXU_PUBLIC_HOST` | 使用自定义域名时填写域名，不带协议 |

环境变量修改后重新部署。在线资料通过短期签名直接传到私有桶，支持单份 20 MiB 的知识区资料。在线论文入口经 Vercel 接收，单份 DOCX 上限为 3.9 MB。PDF 和 PPTX 支持按页预览并下载原件。试卷和论文修正版导出 DOCX，依赖 Windows Office 的 PDF 导出在本机可用。

发给同学前，以两个受邀测试账号完成真实登录、上传、检索、页码预览、原件下载和笔记保存。在第二个账号里测试访问第一个账号的资料和网址，确认无法读到对方内容。再退出验证业务接口和原件下载均需登录。

会话的「资料阅读」侧栏按当前知识区或节点列出 PDF 和 PPTX。选择「针对本页提问」后，课件证据只取所选页。云端支持 PDF 原页和 PPTX 图文预览。PPTX 通过 Python 重建静态 SVG，可显示常见文字、图片和图形。复杂图元或预览超出大小限制时，可查看提取的文字或下载原件。Windows 若安装了 PowerPoint，会优先使用 Office 原生导出。

云端受邀账号在「设置」里保存自己的模型地址、模型名称与 API Key，再测试已保存配置。个人密钥以 AES-GCM 密文保存到该账号的 `zhixu.settings` 行，绑定账号和接口地址。浏览器只收到是否配置的状态，可保留、替换或移除密钥。修改接口地址时须重新填写密钥，或先移除原密钥。生产和预览共享数据库时，部署须使用同一把加密密钥。轮换前应安排已有密文迁移或安排账号重新填写密钥。

## 反馈问题与课堂音频

反馈功能使用独立的 `20261201140000_workspace_feedback.sql`。先在预览数据库应用迁移，在 Vercel Preview 设置 `ZHIXU_FEEDBACK_ENABLED=1`，再登录提交一条测试反馈。核对 `zhixu.feedback` 中的反馈编号、时间和正文后，在生产数据库应用同一迁移并启用正式环境。

录音功能需要常驻 Python 3.11+ 进程。识别主机准备就绪后再应用 `20261201140100_classroom_transcriptions.sql`，该迁移新增转写任务表、Worker 角色和私有音频桶。给迁移创建的 `zhixu_audio_worker` PostgreSQL 角色启用 LOGIN 并设置独立密码，连接串参考上面的事务池配置。另预建一个专用 Supabase Auth 账号，确认邮箱，并在服务端将其 `app_metadata.zhixu_audio_worker` 设置为 JSON 布尔值 `true`。这个账号只用于音频桶的读取和清理。保持它的 `zhixu_invited` 未设置。音频桶及 Storage 全局上限应至少支持 45 MiB。

在识别主机配置以下环境变量。

| 变量 | 用途 |
| --- | --- |
| `ZHIXU_AUDIO_DATABASE_URL` | 专用 `zhixu_audio_worker` 事务池连接串 |
| `SUPABASE_URL` / `SUPABASE_PUBLISHABLE_KEY` | 与在线版相同的项目和公开密钥 |
| `ZHIXU_AUDIO_WORKER_EMAIL` / `ZHIXU_AUDIO_WORKER_PASSWORD` | 专用 Auth 账号凭据，只配置在识别主机 |

```sh
python -m pip install -r requirements-transcription.txt
python -m transcription_worker
```

配置进程管理器自动重启并持久缓存模型。首次运行识别会下载 Whisper small 模型。先在 Vercel Preview 设置 `ZHIXU_TRANSCRIPTION_ENABLED=1`，用两个测试账号验证签名直传、账号隔离、转写、插入笔记和清理。使用目标主机跑通一份接近 90 分钟、低于 45 MiB 的样例，记录耗时与术语表现，再启用正式环境。关闭入口后可保留进程运行，处理已提交任务和临时文件。

TUS 浏览器组件是 `tus-js-client` 4.3.1，MIT 许可证随 `web/vendor/tus` 一并分发。

## 在本机验证受邀账号

依赖安装后，在项目目录打开 PowerShell，将示例值替换成 Supabase 项目的 API 地址、publishable key 和测试用户的 UUID。以下命令使用单独的临时数据目录，并按账号存储 SQLite 数据和本机文件。

```powershell
$env:VERCEL = '0'
$env:ZHIXU_CLOUD = '0'
$env:ZHIXU_LOCAL_DEMO = '0'
$env:ZHIXU_AUTH_REQUIRED = '1'
$env:SUPABASE_URL = 'https://<project-ref>.supabase.co'
$env:SUPABASE_PUBLISHABLE_KEY = '<publishable-key>'
$env:ZHIXU_MAIN_USER_ID = '<test-user-uuid>'
$env:ZHIXU_AUTH_USER_IDS = $env:ZHIXU_MAIN_USER_ID
$env:ZHIXU_DATA_DIR = Join-Path $env:TEMP ('zhixu-preview-' + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8788
```

打开 `http://127.0.0.1:8788/`，在登录页输入测试账号的邮箱和密码。本机允许配置一个或两个明确的 UUID，两个 UUID 用逗号分隔，且须包含主账号 UUID。
