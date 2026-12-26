# Filet M2 部署 Runbook — 裸 Ubuntu 22.04 到全服務上線

> 目標實例（已建議、尚未開）：AWS Lightsail，2GB RAM / 2vCPU / Tokyo / Ubuntu 22.04。
> 本文件假設從乾淨系統開始，逐步指令執行到位。**部署日零設計決策**——所有需要人工判斷
> 或人工填值的地方，本文件明列指令與佔位符，不留「到時候再想」的空白。
>
> 範圍：key-service + Public API + 引擎多實例（後端）＋ dashboard（前端，Next.js）＋
> nginx 反代 + TLS。**不含**：律師背書（M0 gate，非工程項）、Stripe/M3 範疇。
>
> 參考：
> - `docs/superpowers/specs/2026-07-17-m2-onboarding-dashboard-design.md`（三層隔離設計、不變量）
> - `docs/superpowers/plans/2026-07-17-m2-publicapi.md`（移交部署清單、實作細節、opus 審查結論）
> - `deploy/filet-keysvc.service`、`deploy/filet-api.service`、`deploy/filet-follower@.service`、
>   `deploy/filet-dashboard.service`、`deploy/nginx-filet.conf`（本次新增，與本文件配套）

## 0. 佔位符總表

執行前先決定以下值（部分只有拿到 Lightsail 實例與網域後才能定案——見附錄 A「部署日需使用者決策」）：

| 佔位符 | 說明 | 填入方式 |
|---|---|---|
| `FILET_DOMAIN_PLACEHOLDER` | 對外網域（例如 `filet.example.com`），DNS A 記錄需先指到 Lightsail 靜態 IP | 使用者決定，見附錄 A |
| `FILET_LIGHTSAIL_IP_PLACEHOLDER` | Lightsail 靜態 IP | 開實例後取得 |
| `REPLACE_WITH_NETWORK` | ⭐ `filet-api.service` 的 `FILET_API_NETWORK`：`testnet` 或 `mainnet`。**這台機器是測試機就填 `testnet`**——填錯＝整台機器對主網真實資金下單。2026-07-19 起改為佔位符（原硬編 `mainnet`），見 §5.3 | 依機器定位決定，見 §5.3 |
| `FILET_BUILDER_ADDR_PLACEHOLDER` | 我方 builder 錢包地址（`FILET_BUILDER_ADDR`／`filet-api.service` 的 `FILET_BUILDER_ADDR`） | 使用者決定，見附錄 A |
| `FILET_ADMIN_ADDRESSES_PLACEHOLDER` | admin 白名單地址（逗號分隔） | 使用者決定，見附錄 A |
| `FILET_GIT_REMOTE_PLACEHOLDER` | ~~repo 取得方式，本 repo 目前無 git remote~~ **已於 2026-07-19 更新**：repo 已有私有 remote（`git@github.com:jimlai1005/Spark.git`），但部署改採 rsync 推碼、不用 git clone——見 §3.2 | 不適用（見 §3.2） |

---

## 1. 系統準備

### ⚠️ 前置：Lightsail 雲防火牆（本機 ufw 之外的另一層）（2026-07-19 實機部署修正）

Lightsail 實例有**獨立於 ufw 的雲端防火牆**，預設只放行 22。未開 80/443 時：
外網完全連不到、且 **Let's Encrypt 的 HTTP-01 challenge 會逾時失敗**（憑證簽不下來）。

操作：Lightsail Console → 實例 → Networking → IPv4 Firewall → 新增 HTTP(80) 與 HTTPS(443)。
（此步**無法用 CLI 完成**，除非 IAM user 有 lightsail:* 權限。）

驗證（從**外部**機器）：

```bash
nc -z -w5 <IP> 80 && echo "80 OPEN"; nc -z -w5 <IP> 443 && echo "443 OPEN"
```

```bash
# 以有 sudo 權限的一般帳號登入（Lightsail 預設 ubuntu 帳號）
sudo apt-get update && sudo apt-get -y upgrade
sudo apt-get -y install build-essential curl git ufw fail2ban unattended-upgrades

# 防火牆：只開 22（SSH）/80（ACME + redirect）/443（TLS）
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
sudo ufw status verbose   # 驗收：三條 ALLOW 規則，其餘 deny

# fail2ban：sshd 預設 jail 就足夠（Lightsail 已用金鑰登入，此為縱深防禦）
sudo systemctl enable --now fail2ban
sudo fail2ban-client status sshd   # 驗收：Status for the jail: sshd 正常輸出

# 自動安全更新（降低長期未 patch 風險；不影響本 runbook 其餘步驟）
# ⚠️ 非互動式寫法（2026-07-19 實機部署修正）——`dpkg-reconfigure -plow` 會跳互動視窗，
# 批次 SSH 部署（無 tty）跑不了，會卡住整個部署腳本。
echo "unattended-upgrades unattended-upgrades/enable_auto_updates boolean true" | sudo debconf-set-selections
sudo dpkg-reconfigure -f noninteractive unattended-upgrades
```

---

## 2. 三個 OS user 建立與目錄權限

三層隔離對應設計文件的元件拓撲：`filet-engine`（金鑰生成/持有＋引擎）、`filet-api`
（對外 web，只能經 socket 問 key-service，讀不到金鑰）、`filet-dashboard`（前端，只呼叫 API）。
全部 `--system --no-create-home --shell /usr/sbin/nologin`（不可互動登入）。

```bash
sudo groupadd --system filet-engine
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --gid filet-engine filet-engine

sudo groupadd --system filet-api
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --gid filet-api filet-api

sudo groupadd --system filet-dashboard
sudo useradd --system --no-create-home --shell /usr/sbin/nologin --gid filet-dashboard filet-dashboard

# 關鍵：filet-api 必須是 filet-engine 群組的「附加成員」，key-service 的 unix socket
# 檔案 owner:group = filet-engine:filet-engine、mode 660——filet-api 要能 connect()
# 就得在這個群組裡（spec：「socket 檔 owner filet-engine、group 含 filet-api」）。
# SO_PEERCRED（見 §8 驗收 2）是這層之上的第二道防線，不是取代它。
sudo usermod -aG filet-engine filet-api

id filet-api   # 驗收：groups 輸出含 filet-api 與 filet-engine 兩者
```

### 目錄與權限表

| 路徑 | owner:group | mode | 建立方式 | 用途 |
|---|---|---|---|---|
| `/opt/filet/spark` | `root:root` | `755` | 手動 mkdir（§4） | repo checkout，三個 service user 都要能讀+執行（唯讀） |
| `/opt/filet/spark/web` | `root:root`（build 產物） | `755` | §4.2 `deploy/ops/web_build_swap.sh` 換入後 | Next.js build 輸出，filet-dashboard 讀+執行（build 在樹外、ubuntu 擁有的 `/opt/filet/web-build`） |
| `/etc/filet/keys` | `filet-engine:filet-engine` | `700` | 手動 mkdir | agent key 根目錄；子目錄/檔案由 `EnvFileKeyStore` 自己建（子目錄 700、`agent.key` 600） |
| `/etc/filet/followers` | `filet-engine:filet-engine` | `700` | 手動 mkdir | per-follower `<id>.env`（640，見 `deploy/follower.env.example`） |
| `/var/lib/filet-api` | `filet-api:filet-api` | `0750`（systemd `StateDirectory` 預設） | 由 `filet-api.service` 的 `StateDirectory=filet-api` 自動建立 | `api.db`、`pending.json` |
| `/run/filet` | `filet-engine:filet-engine` | `0750`（`RuntimeDirectoryMode` 見 `filet-keysvc.service`） | 由 `filet-keysvc.service` 的 `RuntimeDirectory=filet` 自動建立（服務啟動時） | `keysvc.sock`（socket 檔本身 660，見 `serve_forever` chmod） |
| `/opt/filet/state/<account_id>` | `filet-engine:filet-engine` | `700` | 由 `filet-follower@.service` 的 `ReadWritePaths` 隱含要求，首次啟動前手動 `mkdir -p` | 單一 follower 引擎狀態根（kill-switch 不連坐）。⭐ **維持 700，不要為了健康面板放寬**——面板改讀引擎發布的心跳，見 §5.6 |
| `/var/lib/filet-exchange` ＋ `…/engine` | 見 §5.5.1（**owner/group 對調的兩層**） | `0750` | 手動 mkdir（§5.5.1） | 兩個單向通道：根層 API 寫／引擎讀（客戶簽章記錄），`engine/` 引擎寫／API 讀（健康心跳） |
| `/opt/filet/spark/var/filet` | `root:root` | `755` | 手動 mkdir（§5.5） | leader 白名單與 follower manifest 的所在目錄 |
| `/opt/filet/spark/var/filet/leaders.json` | **`root:root`** | **`644`** | 手動建立（§5.5，範本 `deploy/leaders.json.example`） | ⭐ 策劃 leader 白名單。**承重點：filet-api 必須寫不到**——它被打穿時攻擊者能改 pending/manifest，唯獨改不了這份檔，引擎每輪的二次驗證才擋得住 |

```bash
sudo mkdir -p /opt/filet/spark
sudo chown root:root /opt/filet/spark && sudo chmod 755 /opt/filet/spark

sudo mkdir -p /etc/filet/keys /etc/filet/followers
sudo chown filet-engine:filet-engine /etc/filet/keys /etc/filet/followers
sudo chmod 700 /etc/filet/keys /etc/filet/followers

# /var/lib/filet-api 與 /run/filet 不手動建——分別由 filet-api.service 的
# StateDirectory、filet-keysvc.service 的 RuntimeDirectory 在服務啟動時自動建立並設好權限
# （手動 mkdir 反而可能權限不一致，見 §9 回滾一節的常見誤區）。
```

---

## 3. Python 3.11 + uv 安裝、repo 部署

### 3.1 uv + Python 3.11

不依賴 Ubuntu 22.04 內建的 Python 3.10（`pyproject.toml` 要求 `>=3.11`）——用 uv 自帶的
Python 管理，不需要 deadsnakes PPA。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source "$HOME/.local/bin/env"   # 或重新登入 shell
uv --version                     # 驗收：印出版本號

# ⚠️ 必須指定安裝路徑（2026-07-19 實機部署修正）
# 預設會裝進 /home/ubuntu/.local/share/uv/python，但所有 systemd unit 都設了
# ProtectHome=true——venv 的 interpreter symlink 會指向服務讀不到的 /home，服務必定起不來。
sudo mkdir -p /opt/filet/python && sudo chown ubuntu:ubuntu /opt/filet/python
export UV_PYTHON_INSTALL_DIR=/opt/filet/python
uv python install 3.11
uv python list | grep 3.11       # 驗收：3.11.x 已安裝
```

> `export UV_PYTHON_INSTALL_DIR=...` 只在目前 shell session 生效。若中途登出重進再執行
> §3.2 的 `uv sync`，記得重新 `export` 一次，否則 `uv sync` 會退回預設路徑另外裝一份到
> `/home`，重蹈同一個 bug。venv 是否乾淨的實際驗證在 §3.2（`readlink -f .venv/bin/python`）。

### 3.2 repo 部署（rsync 推碼，2026-07-19 實機部署修正）

> repo 其實已有私有 remote（`git@github.com:jimlai1005/Spark.git`）——原文件寫「本 repo
> 目前無 git remote」已過時。但本次部署刻意不在伺服器上執行 `git clone`：這是私有 repo，
> 在伺服器放 GitHub 存取憑證（deploy key／PAT）多一份要管理的機密。改採 **rsync 推碼**：
> 直接從本機把工作樹同步過去，伺服器端全程不需要任何 GitHub 存取權限。

> ⚠️ **exclude 清單同時是機密邊界，不只是體積優化**（2026-07-19 審查發現）。
> 前四項擋的是 `.env`／`.env.*`／`*.key`／`.git`。原清單只排除「大／可再生」的目錄，
> **沒有任何一項是機密**——而 `.gitignore` 明列 `.env` 與 `.env.*`，代表這類檔案在
> 開發者的工作樹裡是預期會存在的。一旦存在，舊清單就會把它推上正式機（撞紅線 2：
> 私鑰不得離開本機）。這是**潛在風險而非已發生的外洩**：撰寫本註記時工作樹內
> 恰好沒有這些檔案。新增 exclude 時不要只想「這個大不大」，要想「這個外洩會怎樣」。

> ⚠️ **`uv.lock` 必須在兩段 rsync 都 exclude**（2026-07-20 審查發現，**行為與敘述不符**）。
> 本節下方寫著「`uv.lock` 是 gitignored，僅存在此機（＝伺服器）」，但它**沒有出現在
> 任何一段的 exclude 清單裡**——所以每次部署其實都是**本機的 lock 蓋掉伺服器的**。
> 敘述說 A、行為是 B，這個不一致本身就是問題：本次部署無害（依賴沒變），但只要本機
> 曾在不同依賴狀態下解過 lock，下一次部署就會**靜默改動正式機的依賴版本**，而
> `uv sync` 會忠實地照那份 lock 裝——沒有任何錯誤訊息。
>
> 這台機器的本機與伺服器**本來就不是同一個解析環境**：本機是 macOS ＋ Python 3.14，
> 伺服器是 Linux ＋ Python 3.11（§3.1 釘死）。lock 由伺服器自己解、留在伺服器，是這份
> 文件一貫的模型（見下方 `uv sync` 那行、重新部署前的 `chown` 修正、以及附錄 B 記錄
> 解出的版本以便偵測漂移）。修法就是把敘述缺的那一格補上，維持該模型。
>
> **兩段都要加**：第一段少了它 → 本機的 lock 進 `/tmp/spark-sync/`；第二段少了它 →
> `--delete` 會把伺服器上那份**刪掉**（`--exclude` 同時保護目的端的檔案不被 `--delete`
> 清除）。只加一段等於換一種方式弄丟它。

```bash
# 在本機執行 (/Users/jim/projects/spark)：
rsync -az --delete \
  --exclude .env --exclude '.env.*' --exclude '*.key' --exclude .git \
  --exclude node_modules --exclude .venv --exclude .next \
  --exclude __pycache__ --exclude var --exclude .pytest_cache \
  --exclude uv.lock \
  -e "ssh -i <金鑰路徑>" /Users/jim/projects/spark/ ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER:/tmp/spark-sync/
```

```bash
# 回 Lightsail：把暫存目錄搬到正式路徑並修正 owner
sudo mkdir -p /opt/filet
sudo rsync -a --delete \
  --exclude .venv --exclude web/node_modules --exclude web/.next --exclude var \
  --exclude uv.lock \
  /tmp/spark-sync/ /opt/filet/spark/
rm -rf /tmp/spark-sync   # 清掉暫存，不留在 /tmp

# 驗收：伺服器上的 uv.lock 沒有被本次部署動到（mtime 應是上一次在**這台伺服器**跑
# uv sync 的時間，不是剛才那一秒）。首次部署時它還不存在，這行會 No such file——正常。
ls -l --time-style=long-iso /opt/filet/spark/uv.lock 2>/dev/null \
  || echo "（首次部署：uv.lock 尚未產生，下面的 uv sync 會建它）"
```

> ⭐ **伺服器上「沒有 git repo」是刻意的，不是缺陷**（2026-07-19 實機重新部署發現）。
> 第一段 rsync 排除了 `.git`，所以 `/tmp/spark-sync/` 裡沒有 `.git`；第二段的 `--delete`
> 因此會把伺服器上原有的 `/opt/filet/spark/.git` 刪掉——實機已確認它現在不存在。
>
> **不要用「第二段也加 `--exclude .git`」來修**：那會在伺服器留下一份**永遠不再更新**的
> 舊 `.git`，`git log` 會顯示錯誤的版本，比沒有更危險（讓人以為部署的是別的 commit）。
> 正式機不該有 git repo 本來就更好：攻擊面更小、不會有人在上面誤跑 git 指令改動線上程式碼。
>
> 代價是**版本可追溯性**與**回滾**都不能再依賴伺服器上的 git：
> 前者由下面的 `DEPLOYED_VERSION` 標記檔接手，後者見**重寫過的 §9.3**（回滾改由
> 操作者本機驅動）。

```bash
cd /opt/filet/spark

# ⚠️ 重新部署才需要這一段（2026-07-19 實機重新部署發現）：首次部署末尾的
# `chown -R root:root`（本節最後一行）會讓 .venv 與 uv.lock 變成 root 所有，
# 之後以 ubuntu 身分跑 uv sync 一律 Permission denied。首次部署時這兩個路徑
# 還不存在，`|| true` 讓這行在首次部署也能無害地跑過去。
sudo chown -R ubuntu:ubuntu /opt/filet/spark/.venv /opt/filet/spark/uv.lock 2>/dev/null || true

uv sync   # 從 pyproject.toml 解析、產生 .venv/ 與 uv.lock（uv.lock 是 gitignored，僅存在此機）
uv run python -c "import spark; print('spark import OK')"   # 驗收

# 驗證 venv 內零 /home 參照（確認 §3.1 的 UV_PYTHON_INSTALL_DIR 修正生效）：
readlink -f .venv/bin/python    # 應指向 /opt/filet/python/...，不得出現 /home

# 首次部署後，把解出的版本記進本文件（見文末「附錄 B」），避免下次部署解出不同版本造成漂移。

# ⭐ 還原成 root 所有——這一步不是收尾潔癖，是安全邊界：三個 service user 跑的就是
# 這棵樹底下的程式碼，留成 ubuntu 所有＝任何拿到 ubuntu 的人都能改服務執行的程式碼
# （不需要 sudo、不會留下 sudo 稽核紀錄）。重新部署跑完 uv sync 後務必回到這一行。
# ⚠️⚠️ **必須排除 `var/`**（2026-07-30 實機部署發現）：`var/filet/` 底下有引擎自己
# 寫入的檔案（`builder_accrued_snapshot.json`，owner `filet-engine`，600）。無差別
# `chown -R root:root /opt/filet/spark` 會把它收成 root，引擎下次寫 builder 費用
# 快照就 Permission denied——而那是靜默失敗（快照寫不進去不會擋跟單），要等對帳
# 對不上才會發現。`var/` 的權限由 §2 權限表與 §5.5 各自規定，部署不該碰它。
sudo find /opt/filet/spark -path /opt/filet/spark/var -prune -o -print0 \
  | sudo xargs -0 chown root:root
sudo find /opt/filet/spark -path /opt/filet/spark/var -prune -o -print0 \
  | sudo xargs -0 chmod go-w   # group/other 無寫入權（唯讀給三個 service user）

# 驗收：程式碼樹已無非 root 檔案（`.venv/bin` 的幾個 symlink 例外——chown 不跟隨
# symlink，而它們的所在目錄已是 root 且無群組寫入權，改不動）
sudo find /opt/filet/spark -path /opt/filet/spark/var -prune -o ! -user root -print | wc -l
# 驗收：var/ 的 owner 完全沒被動到
sudo ls -la /opt/filet/spark/var/filet/   # builder_accrued_snapshot.json 應仍是 filet-engine

# 驗收：venv 與 repo 根都已回到 root 所有（重新部署時最容易漏的一步）
sudo ls -ld /opt/filet/spark /opt/filet/spark/.venv   # 預期：兩行都是 root root
```

#### ⭐ 最後一步：寫版本標記檔 `DEPLOYED_VERSION`（2026-07-19 實機重新部署發現）

伺服器上沒有 `.git`（見本節上方說明），所以「這台機器現在跑的是哪一版」**只有這個檔知道**。
§9.3 的回滾要靠它判斷「現在是哪一版」，漏寫這一步等於回滾時無從下手。

**寫入方式：本機算值、ssh 寫入（部署完成之後）**——不是先寫進本機工作樹再讓 rsync 帶上去。
理由有三：(1) 標記檔要描述「**實際落地**的東西」，寫在 rsync＋`chown` 都成功之後，才不會
出現「rsync 中途失敗、標記檔卻宣稱新版本」；(2) 不會在本機工作樹留一個未追蹤的檔案
（也就不必為它加 `.gitignore`，更不會讓 `git describe --dirty` 把自己算進去）；
(3) 上面第二段 rsync 的 `--delete` 每次都會先刪掉舊的標記檔（來源 `/tmp/spark-sync/` 裡沒有它），
所以失敗情境是「**標記檔不見了**」這種一眼看得出的大聲失敗，而不是留著一份騙人的舊版本號。

```bash
# 在本機執行 (/Users/jim/projects/spark)，<金鑰路徑> 與上面 rsync 用的同一把：
printf 'commit=%s\ndescribe=%s\ndeployed_at_utc=%s\ndeployed_by=%s@%s\n' \
  "$(git rev-parse HEAD)" \
  "$(git describe --always --dirty)" \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  "$(whoami)" "$(hostname -s)" \
| ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
    'sudo tee /opt/filet/spark/DEPLOYED_VERSION >/dev/null \
     && sudo chown root:root /opt/filet/spark/DEPLOYED_VERSION \
     && sudo chmod 644 /opt/filet/spark/DEPLOYED_VERSION \
     && cat /opt/filet/spark/DEPLOYED_VERSION'
```

預期輸出（`cat` 直接把寫進去的四行印回來，就是驗收）：

```
commit=696e3cfa84152a062eccbfa2a634316ea40c27c6
describe=696e3cf
deployed_at_utc=2026-07-19T13:51:36Z
deployed_by=jim@Jims-MacBook-Pro
```

> ⚠️ `describe` 出現 `-dirty` 字尾＝**推上去的是未 commit 的工作樹**。測試機可接受；
> 正式機看到 `-dirty` 代表這一版在 git 裡不存在，**無法回滾到它**（§9.3 的回滾以 commit
> 為單位）。正式機部署前先把工作樹 commit 乾淨。

> 之後每次重新部署（拉新版本）：重跑上面兩段 rsync（`--delete` 會清掉伺服器上已刪除的
> 檔案，保持與本機工作樹一致），再視情況重跑 `uv sync`（只在依賴有變動時需要）。
>
> 🛑 **但重新部署不是「把本文件從頭跑一遍」**（2026-07-19 實機重新部署發現）：§5.1 的
> `cp` 會靜默清掉 §5.2／§5.3 填進 `/etc/systemd/system/` 的實際值。動 systemd unit 之前
> **先讀 §5.1a**，那一節列出重新部署專屬的備份／還原步驟與其餘會踩到的點。
>
> ⚠️ 兩段 rsync 的 `--exclude` 清單也是重新部署的承重點：少了 `--exclude var`，
> `--delete` 會連 §5.5 的 leader 白名單（`var/filet/leaders.json`）一起刪掉。

---

## 4. Node 20 LTS + 前端 build + dashboard 部署

### 4.0 Swap 與 follower 容量估算（2GB 機型，2026-07-19 實機部署修正）

2GB RAM 機型跑 `npm run build`（§4.2）偶爾會頂到記憶體上限；先建 2GB swapfile 當保險，
免得 build 中途被 OOM killer 打斷。實測本次部署 build 只用到約 3MB swap（代表平常不會
真的觸發），純粹是防禦性配置，不建才是賭運氣。

```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
free -m   # 驗收：Swap 行顯示 2048 total

# 開機自動掛載（持久化，不然重開機後 swap 就沒了）
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
cat /etc/fstab | grep swapfile   # 驗收：有這一行
```

**follower 容量估算（實測值）**：四個常駐服務（keysvc + api + dashboard + nginx，不含
follower）合計約 203MB，`free -m` 的 available 約 1372MB；每個 `filet-follower@` 實例
實測約 55-60MB。以此估算，**約可容納 15-20 個 follower** 才會開始吃到 swap；建議接近
10 個 follower 時就開始盯 `free -m -h`，不要等到逼近上限才注意。

### 4.1 安裝 Node 20 LTS

```bash
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt-get install -y nodejs
node --version   # 驗收：v20.x
npm --version
```

### 4.2 前端 build（2026-11-17 起：另目錄 build 再換入）

> 前提：`web/` 目錄已存在並含 `package.json`/`package-lock.json`，且**線上已有一份可用的 `web/.next`**
> （腳本要拿它當回退版本；首次部署或 `.next` 不存在走下面「舊流程」）。

#### 為什麼改（2026-11-15 事故，見附錄 B 最後一條）

舊流程在線上目錄原地 `npm run build`。`next build` **一開始就清掉舊 `.next`**，所以從 build 開始到
`restart filet-dashboard` 之間，仍在跑的 `next start` 對舊 hash 的 JS／CSS 全回 **400**（頁面無樣式、無互動）；
build 若失敗（11-15 是 `next/font` 抓 Google Fonts 失敗）空窗就拖到修好為止（實際約 3 分鐘）。
新流程：在**另一個目錄**（`/opt/filet/web-build`，**部署樹 `/opt/filet/spark` 之外**）build，**成功**才 rename 換入 `web/.next`，
build 失敗線上完全不受影響；換入後健康檢查失敗自動換回舊版。**每次執行都用自己專屬的 build 工作目錄**
（`/opt/filet/web-build/run-<UTC 時間戳>-<PID>/`）：被中斷的舊 build 若有殘留行程，只會寫它自己的目錄，結構上混不進後續執行的產物。

#### 新流程（一律用這個）

在 `ubuntu` 帳號下、**不是 root**（腳本內需要 root 的動作自己用 `sudo`）：

```bash
# 前置：§3.2 的程式碼同步＋chown root 已做完（web/ 的原始碼是新版）。
# NEXT_PUBLIC_SITE_ORIGIN 無預設、未設即失敗；正式網域是 trade.filet.app（見下方「對外網域」）。
NEXT_PUBLIC_SITE_ORIGIN="https://trade.filet.app" bash /opt/filet/spark/deploy/ops/web_build_swap.sh
```

腳本做的事（`deploy/ops/web_build_swap.sh` 檔頭與步驟註解有逐步說明）：

1. 前置檢查：`NEXT_PUBLIC_SITE_ORIGIN` 已設；`web/.next/BUILD_ID` 存在；維護旗標 `/var/www/maintenance/ON`
   不存在（有就拒絕，`--force` 可略過）；取單一執行鎖；線上 `web/.next` 必須是完整版本（`BUILD_ID` 非空且 `static/` 非空，與回退來源同一判準，否則結束碼 1、不部署）；`filet-api` 必須是 active
   （`filet-dashboard` 的 `Wants=filet-api` 會在重啟時把被刻意停掉的 api 拉起來——2026-10-04 事故；確定要這樣才加 `--allow-api-start`）。
2. 準備 `/opt/filet/web-build`（**先過 BUILD_DIR 護欄**，見下；不存在就 `sudo mkdir -p`、chown 給執行者並在**根目錄**寫標記檔 `.web_build_swap_dir`；`/opt/filet` 是 `root:root 755`）：
   先清掉先前執行留下的 `run-*`（刪不乾淨只警告「沒有刪乾淨；下次執行再清」，不算失敗；`run-*` 若是符號連結只移除連結本身）與 `web/` 內殘留的 `.next-prev.deleting-*`／`.next-failed.deleting-*`（見「刪除前先失效」）；
   再建立本次專屬的 `run-<時間戳>-<PID>/`：同步 `web/` 原始碼進去（排除 `node_modules` 與 `web/` 內所有 `.next*` 目錄）、
   `run-*/node_modules` 是指回 `web/node_modules` 的**符號連結**（不複製）、`web/.next/cache` 複製過去保留增量編譯快取。
3. 在 `run-*` 內執行 `npm run build`，輸出寫到 log 檔（預設 `mktemp` 產生的 `/tmp/web_build_swap.log.XXXXXX`，權限 0600；`LOG_FILE` 無法建立或寫入就在前置檢查直接失敗，不降級）；
   失敗印 log 末 30 行並非零退出，**`run-*` 保留供排查，路徑寫在最終狀態報告**。
4. 驗證產物：`run-*/.next` 的 `BUILD_ID` 非空、`static/` 非空。
5. **換入**：舊 `web/.next-prev` 先 rename 成 `.next-prev.deleting-<PID>` 再刪 → `web/.next` 改名 `web/.next-prev` → `run-*/.next` 改名為 `web/.next`
   （同一檔案系統 rename；新 `.next` 在換入前已先設為 `root:root`、`go-w`，§4.4 的安全前提）。**從這一步前一刻起進入不可中斷階段**（見下「訊號」）。
   換入成功後本次的 `run-*` 已沒有用（`.next` 被 rename 走），隨即刪除。
6. `sudo systemctl restart filet-dashboard`。
7. 健康檢查（最多 30 秒）：`http://127.0.0.1:3000/` 回 200，且首頁 HTML 引用的**每一個** `/_next/static` JS／CSS 都回 200。
8. 失敗 → 自動回退：`.next` → `.next-failed`（留作排查）、`.next-prev` → `.next`、再重啟、再健康檢查。
   換入步驟的任何指令回報失敗時，腳本以**檔案系統實況**決定下一步（`.next` 已是新版 → 視為已換入、走自動回退；`.next` 缺席且 `.next-prev` 完整 → 還原；兩者皆非 → 結束碼 5），
   不是只看指令的回傳碼。
9. 結束 → 一律印**最終狀態報告**（成功印 stdout、否則印 stderr，兩者都同時寫入 log 檔）：結束碼、`.next`／`.next-prev`／`.next-failed` 各自的 `BUILD_ID`（或「不存在」）、
   以及**下一步該執行的確切指令**。報告只陳述實際發生過的事，其中兩行專門講重啟：
   `最後一次成功重啟：<當時 .next 的 BUILD_ID｜本次執行未成功重啟過>`、
   `目前 .next 與正在服務的版本：<…>`，這一行**只有三種寫法**，依「最近一次重啟嘗試」的結果：
   成功 → 比較當時的 `BUILD_ID` 與目前 `.next`，寫「一致」或「不一致——檔案已變更但尚未重啟」；
   **失敗 → 「未知——最近一次重啟指令失敗，服務可能已停止；以 `systemctl is-active filet-dashboard` 與健康檢查為準」**（`systemctl restart` 失敗後服務多半已停，腳本不推測正在服務的是哪一版）；
   **未嘗試重啟 → 「服務未被本次執行重啟（仍是執行前啟動的行程）」**（若 `.next` 已與執行開始時不同，加註「檔案已變更但尚未重啟」）。
   原則：報告每一行都是腳本**確實知道**的事；不知道就寫「未知」並說明怎麼查。另有健康檢查結果與 `build 工作目錄`（已刪除／保留供排查）。

**結束碼＝腳本結束時的實際最終狀態**（由檔案系統實況得出，不是流程中最後一個失敗碼）：

| 結束碼 | 模式 | 最終狀態（結束時必為真） |
|---|---|---|
| 0 | 一般 | `.next` 是新版、已重啟、健康檢查通過；`.next-prev` 是舊版 |
| 0 | `--rollback` | `.next` 是原 `.next-prev` 的版本、已重啟、健康檢查通過 |
| 1 | 兩者 | 線上的 `.next` 未變、服務未重啟；若在換入步驟中止，更早的 `.next-prev` 可能已被移除（`--rollback` 的前置檢查會如實拒絕） |
| 2 | 兩者 | 用法錯誤（未知參數、`HEALTH_TIMEOUT_S` 為 0、非數字或不在 1–600 之間），未動任何東西。報告的「模式」寫「未定（參數錯誤）」、「最後一次成功重啟」與「目前 .next 與正在服務的版本」兩行寫「（參數錯誤，未檢查）」、「下一步」只說「參數錯誤…修正參數後重跑（`--help` 看用法）」——腳本未做任何檢查與改動，報告僅列出目錄現況，不對服務行程、線上狀態或是否需要回退做任何斷言 |
| 4 | 一般 | 新版曾換入但失敗，已自動回退：`.next` 是舊版、已重啟、健康檢查通過；失敗的新版在 `.next-failed`（`.next-prev` 此後不存在） |
| 5 | 兩者 | 其他一切，**需要人處理**：`.next` 缺席、回退的 rename 失敗、回退後重啟失敗、回退後健康檢查失敗、`--rollback` 的重啟或健康檢查失敗… |
| 129／130／143（141） | 兩者 | 只可能發生在**可中斷階段**（HUP／INT／TERM）：`web/` 未被改動，語意同 1。141（PIPE）為保留碼：輸出一律吞掉寫入錯誤，正常不會出現 |

結束碼 1 的「下一步」**依模式區分**（被訊號中斷的 129／130／143 另有固定一句：「被訊號中斷，線上未受影響；直接重跑即可」，兩種模式共用）：
- 一般模式：**線上未變，排除原因後直接重跑；不要執行 `--rollback`**（沒有任何東西需要回退——`--rollback` 只用於結束碼 5 且 `.next` 缺席，或你事後自行判斷新版有問題）。
- `--rollback` 模式（被拒絕或失敗而 `web/` 未動）：**回退沒有執行**，線上未變；依上面 ERROR 的指示處理後重跑 `--rollback`——維護旗標 → 確認後加 `--force`；
  `filet-api` 非 active → 確認後加 `--allow-api-start`；另一個執行持有鎖 → 等它結束；`.next-prev` 不是完整版本 → 沒有可回退的版本，走整包重部署（§9.3）。
結束碼 5 時看報告的「下一步」，腳本依實況只印一種：

- `.next` 缺席且 `.next-prev` 完整 → `bash /opt/filet/spark/deploy/ops/web_build_swap.sh --rollback`（復原模式，見下）。
- 檔案已換回舊版、只差重啟（重啟指令失敗）→ 印出 `RESTART_CMD` 本身（例如 `sudo systemctl restart filet-dashboard`）：**只要重啟一次，不要重部署**。
- 無法回退（`.next-prev` 不是完整 bundle）且 `.next` 是新版 → 整包重部署（§9.3）。
- 其餘 → 明講目前線上 `.next` 的 `BUILD_ID`，並列出檢查項目（log 檔、`journalctl -u filet-dashboard`、`curl` 健康檢查網址）。

**訊號（兩個階段）**：

- **可中斷階段**（前置檢查、準備 `web-build`、build、驗證產物）：INT／TERM／HUP 照常結束腳本，**線上完全不受影響**（結束碼 130／143／129，`web/` 不變）。
  build 會被「**盡力**」終止：有 `setsid` 時 build 在新 session，對整個行程群組送 TERM；沒有 `setsid`（macOS）只終止直接子行程，`npm` 底下的孫行程可能殘留。
  殘留行程**不影響任何後續執行的產物**——每次執行用獨立的 `run-*` 目錄，殘留行程只會寫它自己的目錄；下一次執行開頭會清掉舊的 `run-*`。
- **不可中斷階段**（從「第一個會改動 `web/` 的指令之前」到腳本結束：換入、重啟、健康檢查、自動回退、最終狀態報告；`--rollback` 則從第一個 rename 之前起）：
  INT／TERM／HUP／PIPE **一律忽略、不再恢復**，子行程（`sudo`、`mv`、`systemctl`、`curl`）繼承被忽略的訊號，所以對整個行程群組送訊號（Ctrl-C、ssh 斷線）也打不斷它。
  進入時腳本會印一行「從這裡開始不可中斷，最長約 N 秒」（N 由 `HEALTH_TIMEOUT_S` 推得；預設一般模式約 240 秒、`--rollback` 約 120 秒；`HEALTH_TIMEOUT_S` 會正規化成十進位整數，`08` 當 8，必須在 1–600 之間，0、非數字與超出範圍拒絕並回 2）。
  所有輸出都吞掉寫入錯誤（終端機或管線不在了也不會結束），並同時寫進 log 檔，所以 ssh 斷線後仍可事後讀 log 檔的最終狀態報告。
  **想中止就只有 `kill -9`**——那是唯一會留下不一致狀態的手段（可能留下沒有 `.next` 的 `web/`，此時用 `--rollback` 復原）；不要這樣做。
  不可中斷階段內收到訊號，結束碼與「沒有收到訊號」完全相同（0 或 4，`--rollback` 為 0）。

**BUILD_DIR 護欄（2026-11-17 審核 C1）**：腳本會對 `BUILD_DIR` 做 `sudo chown -R` 並清理其中的 `run-*`，指錯位置會把整棵樹交給 ubuntu、刪掉裡面的東西，
所以在步驟 2 動到它之前，先以**實體路徑（解析符號連結）**檢查：不得是 `/`、不得等於 `WEB_DIR`、不得是 `WEB_DIR` 的上層（例如誤設成 `/opt/filet`
會連 follower 帳本一起刪）、不得位於 `WEB_DIR` 之內；且腳本只操作「自己建立的目錄」——不存在就建立並寫標記檔 `.web_build_swap_dir`，
已存在的**空**目錄也會認領並寫標記檔，已存在、非空、沒有標記檔就**拒絕**（非零退出、什麼都不動）。覆寫 `BUILD_DIR` 前請先理解這一條；
被拒絕時不要為了通過而手動 `touch` 標記檔，先確認那個目錄真的可以被整個覆蓋。

**刪除前先失效（2026-11-17 第四輪審核 W2）**：任何要刪除 `.next-prev` 或 `.next-failed` 的地方，一律**先 rename 成 `<名稱>.deleting-<PID>` 再刪**。
rename 失敗 → 該步驟中止、原目錄完好（換入中止＝結束碼 1；回退中止＝結束碼 5，`.next` 未動）；rename 成功後刪除失敗只留下垃圾目錄——它**不是**回退來源
（名字不是 `.next-prev`），腳本印警告、流程繼續，下一次執行的步驟 2 會清掉。這樣「刪一半的殘骸」永遠不會頂著會被 `--rollback` 當成回退來源的名字。

**`.next-prev` 的存在規則（單一規則）**：只在「**腳本成功換入之後，到下一次 §3.2 部署、下一次腳本執行（第 5 步會先把它 rename 掉再刪）、或任何一次回退之前**」存在。
只保一版，不是歷史。§3.2 的第二段 `--delete` 同步會清掉 `web/.next-prev` 與 `web/.next-failed`（它們在部署樹內、不在 exclude 清單裡）；
自動回退（結束碼 4）與 `--rollback` 成功之後，它已被換回成 `.next`，同樣不存在。
**能不能回退一律以 `--rollback` 的前置檢查為準，不要靠人判斷**：`.next-prev` 必須是完整 bundle（`BUILD_ID` 非空**且** `static/` 存在且非空，與 build 後的產物驗證同一判準），否則它拒絕（什麼都不動），要回退只能整包重部署（§9.3）。
`/opt/filet/web-build` 在部署樹**之外**，不受 §3.2 的 `--delete` 影響；它是 `ubuntu` 所有的工作區，**不被任何服務執行**，換入線上的只有先 `chown root:root` 過的 `.next`。
根目錄平常只有標記檔 `.web_build_swap_dir`；執行中另有本次的 `run-*`，成功後刪除、失敗時保留供排查（路徑在報告裡），下一次執行開頭清掉。

**回退**（新版剛由腳本換入、健康檢查也過了，但事後發現有問題；**且之後沒有再跑過 §3.2**）：

```bash
bash /opt/filet/spark/deploy/ops/web_build_swap.sh --rollback
```

`--rollback` 不 build：先檢查 `web/.next-prev` 是完整 bundle（`BUILD_ID` 非空且 `static/` 非空），否則拒絕並說明「沒有可回退的版本」，**什麼都不動**；
通過才把 `.next` 搬到 `.next-failed`、`.next-prev` 換回 `.next`、重啟並健康檢查（成功回 0；回退後健康檢查失敗回 5）。
同樣受執行鎖、維護旗標與 `filet-api` active 檢查約束。成功後 `.next-prev` 已被消耗，不能連續回退兩次。
在確認 `.next-prev` 有效**之前**，不會刪除既有的 `.next-failed`（那是上一次失敗的排查證據）。
進入第一個 rename 之前就已是不可中斷階段：期間收到 INT／TERM／HUP（Ctrl-C、`kill`、ssh 斷線）一律忽略，回退照常做完（重啟＋健康檢查），結束碼與沒收到訊號相同。
`--rollback` 的重啟或健康檢查失敗回 **5**，報告會依實況印出下一步（例如只差重啟時印出 `RESTART_CMD`）。

**復原模式（`.next` 缺席時）**：腳本結束時若 `.next` 缺席而 `.next-prev` 完整（結束碼 5），最終狀態報告的「下一步」就是 `--rollback`。
這時 `--rollback` 偵測到 `web/.next` **不存在**且 `.next-prev/BUILD_ID` 有效，就走復原模式：**不碰 `.next-failed`**，直接把 `.next-prev` 換回 `.next`、重啟、健康檢查，
並印出「線上原本沒有 `.next`，已由 `.next-prev` 復原」。這是 `.next` 缺席時**唯一**該用的指令——不要自己手動搬。

> ⚠️ **不要自己手動搬 `.next-prev`／`.next`**（2026-11-17 審核 C2）：`.next-prev` 不在時（§3.2 rsync 之後、自動回退之後、`--rollback` 之後），
> 照舊版文件「先把 `.next` 搬到 `.next-failed`、再把 `.next-prev` 搬回來」做，第一步會成功、第二步失敗——線上 `.next` 已被搬走，前端整站掛掉。
> 回退一律走 `--rollback`，它先驗前提再動手。`.next-prev` 不在就整包重部署（§9.3）。

**不再需要在 build 前把整個 `web/` chown 給 ubuntu**（舊流程那一步已移除）：build 發生在樹外、ubuntu 擁有的
`/opt/filet/web-build/`（因此 §3.2 的「`/opt/filet/spark` 樹內無非 root 檔案」驗收在前端部署後仍為 0），線上的 `web/` 與 `web/.next` 全程是 `root:root`，唯一的寫入是腳本內以 `sudo` 做的
rm／mv／chown；因此「build 後必須還原 root、漏了就留下 ubuntu 可改的前端 bundle」這個最容易漏的一步也不存在了。
唯一例外是依賴更新（下一段）。收尾驗收照舊：

```bash
sudo ls -ld /opt/filet/spark/web /opt/filet/spark/web/.next   # 預期：兩行都是 root root
```

#### `package-lock.json` 有變動時（需要重裝依賴）

腳本**不**裝依賴，只借用線上 `web/node_modules`。`package-lock.json` 沒變就不要 `npm ci`
（它會先刪光 `node_modules` 再全裝，期間線上 server 尚未載入的模組會讀不到）。有變動時，先單獨處理依賴，再跑腳本。

> ⚠️ **這個情形下「build 失敗線上完全不受影響」的保證不成立**：依賴是在線上 `web/node_modules` 原地換掉的，
> 一旦 `npm ci` 完成而後面的 build 失敗，線上仍在跑的舊 `.next` 會配上新依賴（可能不相容）；`npm ci` 進行中線上也可能讀不到模組。
> 建議在維護窗進行（開維護旗標、必要時 `--force`），`npm ci` 與腳本跑完、健康檢查通過後再關閉。

```bash
# 只動 node_modules，不碰 .next（那是為了不讓 .next 變成 ubuntu 所有）
sudo chown ubuntu:ubuntu /opt/filet/spark/web
sudo chown -R ubuntu:ubuntu /opt/filet/spark/web/node_modules
(cd /opt/filet/spark/web && npm ci)
sudo chown -R root:root /opt/filet/spark/web/node_modules
sudo chown root:root /opt/filet/spark/web
sudo chmod -R go-w /opt/filet/spark/web/node_modules
```

#### 對外網域（build 期變數）

2026-08-29 改版起 canonical／OG／sitemap 的對外主機名由 build 期環境變數 `NEXT_PUBLIC_SITE_ORIGIN` 注入
（`NEXT_PUBLIC_*` 是「烤進 bundle」的值，改它必須重 build，改 systemd env 無效）。未設定時前端預設
`https://app.filet.trade`（`web/src/lib/siteOrigin.ts`）——那是**佔位值，沒有 DNS**；2026-10-25 親踩過：
照抄舊範例會把錯的 canonical／OG／sitemap 烤進 bundle，回歸第 4 層「sitemap.xml host 與 HOST 一致」紅。
正式網域是 `trade.filet.app`（nginx server_name 與 certbot 憑證皆為它）。新腳本**不設預設值、未設即失敗**，就是為了擋這件事。

#### 腳本不可用時的舊流程（首次部署、`web/.next` 不存在、或腳本壞了才用）

> ⚠️ **空窗風險**：舊流程在線上目錄原地 build，`next build` 一開始就刪掉舊 `.next`，從 build 開始到重啟之間線上靜態資源全回 400；build 失敗時空窗持續到重跑成功為止（2026-11-15 實例約 3 分鐘）。

> ⚠️ **build 前一定要先把 `web/` 交還給 ubuntu**（2026-07-19 實機重新部署發現）。
> §3.2 結尾的 `chown -R root:root /opt/filet/spark` 是**遞迴**的，`web/` 也被收成 root
> 所有；重新部署時 `web/node_modules`、`web/.next` 更是早就是 root 的了。以 ubuntu
> 身分跑 `npm ci`／`npm run build` 會直接 Permission denied（`npm ci` 要重建
> `node_modules`、build 要寫 `.next`，兩者都在這棵子樹底下）。

```bash
# build 前：把整個 web/ 交給 ubuntu（涵蓋 node_modules 與 .next 兩個實際寫入點）
sudo chown -R ubuntu:ubuntu /opt/filet/spark/web

cd /opt/filet/spark/web
npm ci    # 需要已 commit 的 package-lock.json；若尚無 lock 檔，改用 npm install 並在
          # 部署後把產生的 package-lock.json commit 回 repo（鎖版本，避免下次部署解出不同版本）

# ⭐ 2026-08-29 改版起：canonical / OG / sitemap 的對外主機名由 build 期環境變數
# 注入（NEXT_PUBLIC_* 是「烤進 bundle」的值，改它必須重 build，改 systemd env 無效）。
# 未設定時預設 https://app.filet.trade（web/src/lib/siteOrigin.ts）——那是**佔位值，沒有 DNS**。
# ⚠️ 2026-10-25 親踩：照抄下面這行舊範例（當時寫的是佔位值）會把錯的 canonical/OG/sitemap
# 烤進 bundle，回歸第 4 層「sitemap.xml host 與 HOST 一致」會紅。正式網域是 trade.filet.app
# （nginx server_name 與 certbot 憑證皆為它），每次 build 一律帶這個值：
export NEXT_PUBLIC_SITE_ORIGIN="https://trade.filet.app"
npm run build   # 驗收：`.next/` 產出，無 build error
```

```bash
# ⭐ build 後**必須**還原成 root——這是 §4.4「前端與 filet-api 是不同信任域」的
# 承重點之一：bundle 留成 ubuntu 所有，等於任何拿到 ubuntu 的人都能改前端執行的
# 程式碼（含 §4.4 那道「待簽授權對象 == 使用者所選 leader」的前端防線），
# 不需要 sudo、不留 sudo 稽核紀錄。§4.4 的驗收 1 正是在檢查這一格。
sudo chown -R root:root /opt/filet/spark/web
sudo chmod -R go-w /opt/filet/spark/web

# 驗收：owner 已回到 root（重新部署時最容易漏的一步）
sudo ls -ld /opt/filet/spark/web /opt/filet/spark/web/.next   # 預期：兩行都是 root root
```

#### 正式機首次使用前的確認事項（2026-11-17 已在正式機演練並實際部署一次；結果見本節末「演練與首次部署結果」）

**2026-11-17 已唯讀確認（正式機）**：

- `/opt/filet` 是 `root:root 755`，與 `/opt/filet/spark/web` 在同一個檔案系統（device 66305）——`/opt/filet/web-build` 放得下 rename 換入。
- `/usr/bin/flock`、`rsync`、`npm`、`node`、`curl` 都在；`/run/lock` 是 1777（鎖檔可建）。
- `ubuntu` 的 sudo 免密碼。
- `filet-dashboard` unit 是 `User=filet-dashboard`、`ProtectSystem=strict`、`ProtectHome=true`。

**原列為「仍待正式機首次執行才能確認」的項目（2026-11-17 演練已逐項確認，結果見本節末）**：

- `sudo` 下的 `mkdir -p /opt/filet/web-build`、`chown`、對 `web/` 的 `rm`／`mv` 實際行為（本機測試主要以 `SUDO=""` 跑，部分測試用假的 sudo 包裝來注入失敗與訊號時機；**真 sudo 只能在正式機演練時確認**）。
- Linux 上的 `stat -c %d` 同檔案系統檢查分支（本機只驗過 macOS 的 `stat -f %d` 分支）。
- `flock` 鎖分支（本機只驗過沒有 flock 時的 `mkdir` 備援鎖）。
- systemd 沙箱（`ProtectSystem=strict`）下 `filet-dashboard` 讀取換入的 `root:root` `.next` 並正常服務。
- **Ubuntu 的 sudo（`use_pty`）是否會把訊號轉發給被忽略訊號的子行程**：腳本的不可中斷階段靠「子行程繼承被忽略的訊號」讓 `sudo mv`／`sudo systemctl` 也打不斷；
  本機只用假 sudo（直接 exec）驗證過。真 sudo 在 `use_pty` 下會另開 pty 並自己轉發訊號，行為需在正式機演練時確認（對腳本送 TERM／HUP，看 `mv` 與重啟是否照常完成）。
- **真正的 util-linux `setsid` 分支**：可中斷階段收到訊號時，build 以 `setsid` 自成 session，腳本對 `-PID` 行程群組送 TERM（盡力終止孫行程）。
  本機（macOS）沒有 `setsid`，測試用「假 setsid（`os.setsid()` 後 exec）」執行了這個分支；真的 `setsid` 在呼叫者是行程群組 leader 時會先 fork（背景子 shell 通常不是，需實測 `-PID` 是否打得到 build）。
  這一步只為省資源，正確性由每次執行獨立的 `run-*` 目錄保證，所以即使打不到也只是殘留行程多跑一會兒。
- **bash 5 下 `trap` 忽略訊號的繼承**：本機是 macOS 的 bash 3.2；Ubuntu 的 bash 5 應相同（POSIX：進入 shell 時被忽略的訊號不可再被 trap），但需在正式機實測；
  另一個本機看不到的差異是 `wait`（可中斷階段的 build 等待）與 `printf` 在 EPIPE 時的行為。
- 首次執行前以 `bash -n` 與 `--help` 確認腳本是新版；`filet-api` 為 active。

##### 演練與首次部署結果（2026-11-17，正式機，bash 5.1.16、util-linux 2.37.2、真 sudo 且 `Defaults use_pty`）

演練全部在 `/tmp/wbs`、`/tmp/wbs6` 進行（事後已刪除），不寫 `/opt/filet`、不碰 port 3000。上面每一項的結果：

| 項目 | 結果 |
|---|---|
| 真 sudo 下的 `mkdir`／`chown`／`rm`／`mv` | 符合預期；換入的 `.next` 為 `root:root`、他人不可寫 |
| `stat -c %d` 同檔案系統檢查 | `/opt/filet/spark/web`、`/opt/filet`、`/tmp` 同為 device 66305；`BUILD_DIR` 指到另一個檔案系統被拒 |
| `flock` 鎖 | 第一個執行中，第二個被拒；預設鎖路徑可寫（`fs.protected_regular=2` 不影響） |
| systemd 沙箱下 `filet-dashboard` 讀換入的 `.next` | 正常（首次實際部署：重啟後 1 秒 Ready、首頁與 18 個靜態資源 200） |
| 真 sudo（`use_pty`）＋不可中斷階段 | 重啟期間對整個行程群組送 TERM／HUP／INT，流程照常跑完、結束碼與無訊號時相同 |
| 關掉 ssh 連線 | 重啟到一半強制切斷終端連線，腳本仍跑完，`LOG_FILE` 有完整報告 |
| 輸出讀端提早關閉（EPIPE） | 仍完成自動回退 |
| util-linux `setsid` | build 的 pid＝pgid＝sid；build 期間送 TERM，孫行程一併終止，結束碼 143 |
| `chown -R` 不跟隨符號連結 | 目標檔擁有者不變 |
| 真的 `next build`（port 3999） | build 70 s、換入後首頁 200、18 個靜態資源 200；`run-*` 刪除後重新啟動 `next start`，21 個路徑回應正確、log 無錯 |
| 基本流程（假 build） | 成功換入／build 失敗／自動回退／`--rollback`／無舊版拒絕回退／用法錯誤，結束碼與檔案狀態皆符 |

**演練中發現、需要知道的兩件事**：

1. ⚠️ **重啟步驟沒有逾時，且會等重啟指令的輸出管道關閉**。`do_restart` 用 `$(...)` 收集 `RESTART_CMD` 的輸出；重啟指令若留下**仍持有 stdout／stderr 的背景行程**，
   腳本會停在「步驟 6/9 重啟」直到那個行程結束，而這時已在不可中斷階段（INT／TERM／HUP 無效）。演練時自訂的假重啟指令
   （`cd … && nohup next start … > log 2>&1 &`——`cd &&` 讓 bash 多開一個子 shell，子 shell 仍握著管道）就讓腳本卡了 2 小時 19 分；
   把那個子 shell `kill -9` 後腳本立刻繼續並正常結束（它繼承了被忽略的 TERM，一般 `kill` 無效）。
   **預設的 `sudo systemctl restart filet-dashboard` 不會留下這種行程**（首次實際部署重啟 1 秒完成）。
   判準：自訂 `RESTART_CMD` 時，背景行程的 stdin／stdout／stderr 必須全部導走（`setsid … > log 2>&1 < /dev/null &`，且不要包在 `cd … &&` 的複合指令裡）；
   報告裡的「最長約 N 秒」**不含**重啟指令本身不返回的情況。腳本卡在步驟 6 時：`ls -l /proc/<腳本 PID>/fd` 找它在讀的 pipe，
   再找誰握著同一個 pipe 的寫端。**修法（未做）**：重啟輸出改寫到暫存檔、重啟指令加逾時。
2. **換入的 `.next` 裡有 build 目錄的絕對路徑字串，這是正常的**。`.next/server` 有 44 個檔案含 `/opt/filet/web-build/run-*/…`
   （client-reference manifest 的模組鍵、`next-font-manifest`、`required-server-files.json` 的 `appDir`）；舊流程原地 build 的版本同樣有 46 個檔案含
   `/opt/filet/spark/web/…`。它們是同一次 build 內部互相對照的字串鍵，不是執行期要讀的路徑——`run-*` 刪除後服務照常。
   （plan §14 R6 原本寫的預期「不引用 `run-*` 路徑」是錯的，已在 plan 更正。）

### 4.3 安裝 dashboard systemd unit

```bash
sudo cp /opt/filet/spark/deploy/filet-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
# 先不 enable/start——等 §6 依順序統一拉起
```

### 4.4 ⚠️ 安全前提：前端與 filet-api 必須是不同信任域

**這一節不是操作步驟，是一條部署約束。改動部署拓撲前必須回來讀。**

`/leaders` 換 leader 流程有一道**前端防線**——在喚起錢包前斷言「伺服器回傳的待簽
授權對象 == 使用者所選的 leader」。它擋的是：**filet-api 被打穿後，讓使用者簽下
對攻擊者所選 leader 的真實授權**。客戶的簽章是整套設計裡唯一能回答「這位客戶真的
要求換到他嗎」的東西（見 `src/spark/filet/leader_change.py` 檔頭的威脅模型），
而簽章一旦被騙取，後面引擎的二次驗章會**正常通過**——因為簽章本身是真的。

**這道防線有效的前提是：前端 bundle 由 `filet-dashboard` 服務、檔案 root:root 唯讀，
攻擊者打穿 filet-api 改不到它。** 前端與 API 分屬兩個信任域，斷言才有意義：
被打穿的一方無法竄改做斷言的那一方。

> **⚠️ 若日後改由 filet-api 服務前端 bundle、或兩者同源部署，此防護會靜默失效，
> 且不會有任何測試轉紅。** 攻擊者只要能改到 bundle，就能連同那句斷言一起改掉，
> 而所有測試仍然全綠、所有服務仍然正常運作——沒有任何訊號會告訴你防線沒了。

變更部署拓撲（合併服務、改用同一個進程服務靜態檔、把前端搬到 API 的 static 目錄、
引入會同時代理兩者的 SSR/BFF 層）**之前必須重新評估**，並在此記錄評估結論。

驗收（確認兩者確實是不同信任域）：

```bash
# 1. 前端 bundle 的 owner 必須是 root，且 filet-api 寫不到
ls -ld /opt/filet/spark/web/.next
sudo -u filet-api touch /opt/filet/spark/web/.next/probe 2>&1 | head -1
# 預期：touch: cannot touch ...: Permission denied

# 2. 兩個服務跑在不同 User 底下（同一個 User 就不是兩個信任域）
systemctl show filet-dashboard -p User; systemctl show filet-api -p User
# 預期：User=filet-dashboard / User=filet-api，兩者不同
```

---

## 5. systemd units 安裝順序

**順序理由**：keysvc 先起（socket 要存在，api 才連得到）→ api 次之（dashboard 依賴它做
onboarding）→ dashboard → follower（依帳號 activate 後才起，見 §5.4）。

### 5.1 安裝 unit 檔

> 🛑 **這台機器已經部署過的話：先做完 §5.1a 的步驟 1（備份），再回來跑下面這段。**
>（2026-07-19 實機重新部署發現）下面每一行都會**覆蓋**掉 §5.2／§5.3 曾經填進
> `/etc/systemd/system/` 的實際值，而且是**靜默**的——沒有任何錯誤輸出，服務照樣
> `active`，功能卻已經壞掉。跑完這段之後**不要 start 服務**，先回 §5.1a 步驟 3 還原。
> 首次安裝（`/etc/systemd/system/` 底下還沒有 `filet-*.service`）則直接往下跑。

```bash
sudo cp /opt/filet/spark/deploy/filet-keysvc.service   /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-api.service      /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-dashboard.service /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-follower@.service /etc/systemd/system/
sudo systemctl daemon-reload
```

> 兩個**定時任務**（`filet-leaderboard` 與 `filet-perf-series`）的 unit 不在這裡裝，
> 它們有自己的一節：**§5.7**。不做那一節不影響本節的服務起得來，但 leader 目錄頁
> 會永遠沒有統計、績效序列會永久缺資料點（見該節）。

### 5.1a ⭐⭐ 重新部署既有機器（**不是首次安裝就必讀這節**）

> 編號用 `5.1a` 是刻意的插入步驟——不重編後面的章節號（避免既有交叉引用失效）。
> **本節新增於 2026-07-19（實機重新部署發現）**：原文件只有首次安裝路徑，照著重跑
> 一次會把機器打回未設定狀態。

> 🛑🛑 **本次升級新增一個必填變數：`FILET_LEADERS_PATH`（2026-07-20）**
>
> 現行伺服器上的 `/etc/systemd/system/filet-api.service` **沒有這一行**（它以前靠程式
> 的隱含預設運作）。預設值已被移除，所以**升級後 filet-api 會拒絕啟動**，錯誤訊息是
> `缺少環境變數: FILET_LEADERS_PATH`。這是刻意的 fail-closed，不是故障——理由見 §5.5。
>
> **部署前**先把這一行加進 `/etc/systemd/system/filet-api.service`（repo 版的
> `deploy/filet-api.service` 已內建，跑完下面步驟 2 的 `cp` 就會帶進來；但若你依
> **步驟 0** 判定要跳過 `cp`，就必須手動加）：
>
> ```ini
> Environment=FILET_LEADERS_PATH=/opt/filet/spark/var/filet/leaders.json
> ```
>
> 值必須與 `filet-follower@`、`filet-leaderboard`、`filet-perf-series` 三個 unit 逐字元
> 相同（那三個本來就有這一行）。四邊一致的驗收指令見 **§5.7 驗收 4**。
> 加完 `daemon-reload` ＋ `restart filet-api`，再跑一次 §5.4 的狀態確認。

**問題**：§5.2／§5.3 用 `systemctl edit --full` 把實際值寫進
`/etc/systemd/system/filet-*.service`，而 §5.1 的 `cp` 覆蓋的**正是同一個路徑**。
所以在既有機器上重跑 §5.1，會靜默清掉全部 6 個已填入的值：

| unit | 被清掉的值 | 後果 |
|---|---|---|
| `filet-api.service` | `FILET_API_NETWORK` | ⭐ 變回 `REPLACE_WITH_NETWORK` → **API 拒絕啟動**（唯一會大聲失敗的一個） |
| `filet-api.service` | `FILET_BUILDER_ADDR` | builder 收益歸零／下單帶錯 builder |
| `filet-api.service` | `FILET_SIWE_DOMAIN`、`FILET_SIWE_URI` | SIWE 登入全數失敗（domain 對不上） |
| `filet-api.service` | `FILET_ADMIN_ADDRESSES` | 沒有人是 admin，後台進不去 |
| `filet-keysvc.service` | `FILET_KEYSVC_ALLOWED_UIDS`（§5.2） | SO_PEERCRED 白名單失效 → filet-api 呼不到 key-service |

`FILET_API_NETWORK` 起不來反而是**最幸運**的一個：其餘五個都是「服務照樣 active，
功能靜默壞掉」。所以下面的還原步驟一條都不能跳。

#### 步驟 0：先 diff repo 版與 `/etc` 現行版，決定要不要跑 §5.1 的 `cp`

<!-- 2026-07-20 新增：本次部署實際採用且證明安全的作法 -->

§5.1 的 `cp` ＋ §5.1a 步驟 3 的還原，合起來是「把 6 個實際值換成佔位符、再還原回去」。
**若 repo 版與現行版的差異只是那幾個已填值**，整段就是純風險零收益（中途中斷、還原
迴圈少還原一個、`sed` 撞到特殊字元——每一種都會讓服務靜默壞掉），此時**直接跳過
§5.1 與步驟 3**，只做 `daemon-reload`。

```bash
# 逐一 diff（unit 沒有真正的改動時，輸出應只有那幾行 REPLACE_WITH / 已填值的差異）
for U in filet-keysvc filet-api filet-dashboard filet-follower@; do
  echo "=== $U ==="
  sudo diff -u "/etc/systemd/system/${U}.service" "/opt/filet/spark/deploy/${U}.service"
done
```

判讀：
- **差異只有已填值 vs `REPLACE_WITH_*` 佔位符** → 跳過 §5.1 的 `cp` 與步驟 3，
  這次部署不動 unit 檔。
- **有其他差異**（多／少一行 `Environment=`、`ExecStart`／`ReadWritePaths`／沙箱選項變了）
  → 那些正是本次升級要帶上去的東西，照常跑 §5.1 ＋ 步驟 1／3。
  ⚠️ 本次（2026-07-20）就屬於這一類：`filet-api.service` 多了 `FILET_LEADERS_PATH` 一行。
- 拿不準 → 照常跑完整流程（步驟 1 的備份先做）。多做一次是可回復的，跳錯不是。

#### 步驟 1：覆蓋 unit 之前先備份

```bash
# 帶日期的備份目錄（同一天重跑多次也不互相覆蓋，故帶時分秒）
BACKUP_DIR=/etc/filet/unit-backups/$(date -u +%Y-%m-%d-%H%M%S)
sudo mkdir -p "$BACKUP_DIR"
sudo cp -a /etc/systemd/system/filet-*.service "$BACKUP_DIR"/
sudo chmod 700 /etc/filet/unit-backups "$BACKUP_DIR"   # 內含 admin／builder 位址，不給 other

echo "$BACKUP_DIR"                     # 記下這個路徑，步驟 3 要用
sudo ls -1 "$BACKUP_DIR"               # 驗收：至少有 filet-api.service 與 filet-keysvc.service
```

> ⚠️ `$BACKUP_DIR` 只是目前 shell 的變數，登出就沒了。中途登出重進的話，這樣找回最新那個：
>
> ```bash
> BACKUP_DIR=/etc/filet/unit-backups/$(sudo ls -1 /etc/filet/unit-backups | sort | tail -1)
> sudo ls -1 "$BACKUP_DIR"   # 驗收：確認是你要的那份備份
> ```

#### 步驟 2：照 §5.1 覆蓋 unit 檔

回 §5.1 跑那段 `cp` ＋ `daemon-reload`。**跑完先不要 start 任何服務**，先做步驟 3。

#### 步驟 3：把 6 個值從備份還原回去

> ⭐ 下面的迴圈**刻意不印出任何值**——只印變數名。備份裡含 builder 錢包位址與
> admin 位址，不該出現在部署日誌／終端捲動紀錄／截圖裡。

```bash
for PAIR in \
  filet-api.service:FILET_API_NETWORK \
  filet-api.service:FILET_BUILDER_ADDR \
  filet-api.service:FILET_SIWE_DOMAIN \
  filet-api.service:FILET_SIWE_URI \
  filet-api.service:FILET_ADMIN_ADDRESSES \
  filet-keysvc.service:FILET_KEYSVC_ALLOWED_UIDS
do
  UNIT="${PAIR%%:*}"; VAR="${PAIR##*:}"
  LINE="$(sudo grep -m1 -E "^Environment=${VAR}=" "$BACKUP_DIR/$UNIT" || true)"
  if [ -z "$LINE" ]; then
    echo "★ $UNIT: $VAR 在備份中找不到——手動處理（舊版 unit 可能還沒有這個變數）"
    continue
  fi
  case "$LINE" in
    *REPLACE_WITH*)
      echo "★ $UNIT: $VAR 備份裡仍是佔位符——舊機器本來就沒填好，依 §5.2／§5.3 手動填"
      continue ;;
  esac
  # 用 | 當分隔符：值可能含 /（SIWE URI），但這 6 個值（網路名／hex 位址／網域／
  # https URI／逗號分隔位址／數字 uid）都不含 | 或 &（& 在 sed 取代字串裡有特殊意義）。
  # 未來若有值可能含這兩個字元，這一行要改成逐字元轉義的寫法。
  sudo sed -i "s|^Environment=${VAR}=.*|${LINE}|" "/etc/systemd/system/$UNIT"
  echo "restored: $UNIT $VAR"          # 只印變數名，不印值
done
```

預期輸出：6 行 `restored: ...`，沒有任何 `★`。出現 `★` 就照該行提示手動補，
**補完再往下**——這一節唯一的失敗模式就是「以為還原了，其實少了一個」。

#### 步驟 4：daemon-reload 與驗證

```bash
sudo systemctl daemon-reload

# 驗收 1：兩個 unit 都不再有殘留佔位符（只印檔名與計數，不印值）
grep -c 'REPLACE_WITH' /etc/systemd/system/filet-api.service \
                       /etc/systemd/system/filet-keysvc.service
# 預期：兩行都以 :0 結尾

# 驗收 2：network 確實不是佔位符，且與這台機器的定位相符
#（此值非機密，刻意印出來看——它是填錯代價最高的一個，見 §5.3）
grep -E '^Environment=FILET_API_NETWORK=' /etc/systemd/system/filet-api.service
# 預期：testnet（測試機）或 mainnet（正式機）；出現 REPLACE_WITH_NETWORK 代表步驟 3 沒生效

# 驗收 3：systemd 實際載入的值與檔案一致（daemon-reload 漏跑就會不一致）
#（只比對變數名是否齊全，不印值；--value 的理由見 §5.5.2 驗收 2 的方框）
systemctl show filet-api.service -p Environment --value | tr ' ' '\n' \
  | grep -oE 'FILET_(API_NETWORK|BUILDER_ADDR|SIWE_DOMAIN|SIWE_URI|ADMIN_ADDRESSES)' | sort
# 預期：五個變數名各一行，一個都不缺
```

#### 步驟 5：其餘重新部署會踩到的點（逐一確認）

- **§3.2 `uv sync` 會 Permission denied**——首次部署末尾已把 `/opt/filet/spark` chown 成
  `root:root`；該節已補上「chown 給 ubuntu、跑完還原 root」的步驟，照該節做。
  前端自 2026-11-17 起走 §4.2 的 `web_build_swap.sh`（在樹外的 `/opt/filet/web-build/` build 再換入），
  不再需要 build 前把整個 `web/` chown 給 ubuntu；只有 `package-lock.json` 變動要重裝依賴時才處理 `node_modules`（§4.2 該段）。
- **`var/` 目錄（leaders.json、manifest）靠 rsync 的 `--exclude var` 保護**——§3.2 兩段
  rsync 的 exclude 清單少一個，`--delete` 就會連白名單一起刪掉。跑之前確認 exclude
  清單完整（`.venv`／`web/node_modules`／`web/.next`／`var`／`uv.lock`）。
  <!-- 2026-07-20：uv.lock 補進本清單，理由見 §3.2 上方的方框（原本漏列，導致每次
       部署都是本機的 lock 蓋掉伺服器的，與 §3.2 的敘述矛盾）。 -->
- **本次升級（2026-07-20）多一個必填變數 `FILET_LEADERS_PATH`**——見本節開頭的方框，
  不補會讓 filet-api 拒絕啟動。
- **`/var/lib/filet-exchange` 與 `/etc/filet/keys` 不受重新部署影響**（不在 repo 路徑下），
  但仍值得跑一次 §5.5.1 的驗收確認權限沒被別的操作動過。
- **§6 的 nginx 設定同樣不要重跑**——`cp nginx-filet.conf` 會蓋掉網域代換**與 certbot
  寫進去的 `ssl_certificate` 路徑／HTTP→HTTPS redirect**，症狀是 `nginx -t` 直接失敗
  （憑證路徑變回 `FILET_DOMAIN_PLACEHOLDER`）。反代設定沒改就整節跳過；真的改了就
  先 `sudo cp -a /etc/nginx/sites-available/filet "$BACKUP_DIR"/` 再動，重跑後補做
  `sed` 代換與 `sudo certbot --nginx -d <網域>`（certbot 會重新改寫，不需重新簽發）。
- **§5.7 的兩個 timer unit 可以安全重跑**（那四個檔沒有任何佔位符），但重跑後要記得
  `daemon-reload`。
- **重啟順序照 §9.2**，不要在這裡逐一 `restart`。

### 5.2 填 `REPLACE_WITH_FILET_API_UID`

`filet-keysvc.service` 的 `FILET_KEYSVC_ALLOWED_UIDS` 必須是 `filet-api` 的**實際數字 uid**
（SO_PEERCRED 比對的是 uid，不是使用者名稱）。

```bash
id -u filet-api   # 記下這個數字，例如 998

sudo systemctl edit --full filet-keysvc.service
# 把這一行：
#   Environment=FILET_KEYSVC_ALLOWED_UIDS=REPLACE_WITH_FILET_API_UID
# 改成（用上面 id -u filet-api 印出的實際數字取代 998）：
#   Environment=FILET_KEYSVC_ALLOWED_UIDS=998
# 存檔離開編輯器（systemctl edit --full 會把改動寫到
# /etc/systemd/system/filet-keysvc.service，不動 /opt/filet/spark/deploy/ 底下的原檔）。

sudo systemctl daemon-reload
grep FILET_KEYSVC_ALLOWED_UIDS /etc/systemd/system/filet-keysvc.service   # 驗收：不含 REPLACE_WITH
```

### 5.3 其餘環境變數佔位符

`filet-api.service` 還有五個佔位符要填（同樣用 `systemctl edit --full filet-api.service`）；
另有兩個**選配**的告警鍵（非佔位符，unit 檔預設沒有這兩行）一併列於表尾：

| 變數 | 填入值 |
|---|---|
| `FILET_API_NETWORK` | ⭐ `testnet` 或 `mainnet`。**測試機必須填 `testnet`**——填成 `mainnet` 會讓這台機器連上主網、對真實資金下單。此欄 2026-07-19 起才成為佔位符（原本硬編 `mainnet`），見 `deploy/filet-api.service` 該行註解 |
| `FILET_BUILDER_ADDR` | `FILET_BUILDER_ADDR_PLACEHOLDER`（附錄 A） |
| `FILET_SIWE_DOMAIN` | `FILET_DOMAIN_PLACEHOLDER` 實際網域 |
| `FILET_SIWE_URI` | `https://FILET_DOMAIN_PLACEHOLDER` |
| `FILET_ADMIN_ADDRESSES` | `FILET_ADMIN_ADDRESSES_PLACEHOLDER`（附錄 A，逗號分隔） |
| `FILET_API_TG_BOT_TOKEN` | 選配（2026-07-31 第二批）：filet-api 的營運告警通道——自訂 vault 准入 advisory 檢查 FAIL 時發 TG critical（見 §5.5「自訂 leader 路徑已支援自動偵測」）。unit 檔沒有這一行，需要時自行加 `Environment=` 行 |
| `FILET_API_TG_CHAT_ID` | 同上，與 token 成對設定。**兩鍵任缺一 ＝ log-only**（NullNotifier）：API 照常服務、不擋任何請求，但 advisory 告警只進 journal，不會主動送達任何人 |

> `FILET_API_NETWORK` 一列補於 2026-07-19（**實機重新部署發現**）：它已改為佔位符，
> 但本表漏列，照本表填完會留下 `REPLACE_WITH_NETWORK`，API 直接拒絕啟動
> （`config.from_env` 的 `network not in API_URLS`，fail-closed）。

> 🛑 **升級到 2026-07-20 之後的版本時，`filet-api.service` 多一個必填變數
> `FILET_LEADERS_PATH`**（不是佔位符，repo 版已內建實際值，故不在上表）。
> 舊機器的 `/etc/systemd/system/filet-api.service` 沒有這一行，**升級後 filet-api 會
> 拒絕啟動**（`缺少環境變數: FILET_LEADERS_PATH`）——刻意的 fail-closed，處理方式與
> 完整理由見 §5.1a 開頭的方框與 §5.5。四個 unit 值一致的驗收見 §5.7 驗收 4。

```bash
sudo systemctl daemon-reload
grep -E 'REPLACE_WITH|PLACEHOLDER' /etc/systemd/system/filet-api.service
# 驗收：改完後這個 grep 應該零輸出（找不到任何殘留佔位符）

# ⭐ network 額外單獨確認一次（它是唯一「填錯不會報錯、但會連上主網」的欄位）
grep -E '^Environment=FILET_API_NETWORK=' /etc/systemd/system/filet-api.service
# 預期：testnet（測試機）或 mainnet（正式機）——與這台機器的定位相符才往下走
```

#### ⭐ 選配：`/explore` 候選榜磁碟快取（I-17，2026-08-31）

`FILET_EXPLORE_CACHE_PATH`：`/api/public/explore` index 的磁碟快照，讓 `filet-api`
重啟後第一個請求不必等一輪背景建置（候選池 300 址，約 12 分鐘）就有資料可查。
**2026-09-02 起視為必填**：正式機在 unit 主檔與 drop-in 都沒宣告過它，預設相對路徑
`var/copytrade/explore_index.json` 在 `ProtectSystem=strict` 下落檔失敗（journal 只有
一行「快照落檔失敗（不影響本輪建置結果）」），結果是每次重啟都冷建空榜。正確值是
`/var/lib/filet-api/explore_index.json`（唯一同時滿足「filet-api 可寫」與「在
ReadWritePaths 內」的位置；`/opt/filet/spark/var/filet-api-cache` **不在** ReadWritePaths，
不要用）。正式機以 drop-in 宣告：`/etc/systemd/system/filet-api.service.d/explore-cache.conf`。
快照檔可安全刪除——刪了只是下次啟動走冷建，不影響資金安全或客戶資料。
`scripts/filet_regression_check.py --ssh` 會檢查這個變數是否宣告且落在 ReadWritePaths 內。

```bash
sudo rm -f /var/lib/filet-api/explore_index.json   # 可安全刪除（下次啟動冷建 ~12 分鐘）
```

**2026-09-05（explore/trader 指標統一 plan）**：`EXPLORE_INDEX_VERSION` 2 → 3
（結構不相容，見 `src/spark/publicapi/hl_explore.py` 模組檔頭 D7）。部署後
`/explore` 會回 `building: true` 直到背景重建完成——候選池 300 址 × 每址
3–5 個 HL 呼叫 × 0.7s，約 12–20 分鐘。磁碟快照檔（本節上方的
`explore_index.json`）版本不符會被自動忽略、重新冷建，**不必手動刪除**。

**2026-09-05（Task 8，reviewer 修正輪）**：`EXPLORE_FILLS_MAX_PAGES`（預設 3，
每頁 2000 筆；探索清單與交易員詳情頁**共用同一個**分頁上限，見
`hl_explore.fills_max_pages_from_env()`）——大戶 30 天成交常超過 6000 筆，
實測 0xbf73 為 5887+ 筆，調高前先確認 429 情況。

### 5.4 拉起服務（依序，逐一確認再往下）

```bash
sudo systemctl enable --now filet-keysvc.service
sudo systemctl status filet-keysvc.service --no-pager   # 驗收：active (running)
ls -l /run/filet/keysvc.sock                             # 驗收：srwxrwx--- filet-engine filet-engine

sudo systemctl enable --now filet-api.service
sudo systemctl status filet-api.service --no-pager       # 驗收：active (running)

sudo systemctl enable --now filet-dashboard.service
sudo systemctl status filet-dashboard.service --no-pager # 驗收：active (running)

# follower@<account_id> 不在這裡起——依 spec §7，activate 是人工 CLI 動作
# （見 §5.5 的 activate 指令），只在有帳號完成 onboarding+verify 後才拉起。
# 本 runbook 只負責讓「拉起 follower 的能力」就緒，不代表部署當下就有帳號要拉。
```

### 5.5 ⭐ 建立 leader 白名單（**不做這步，第一個選 leader 的客戶就會卡死**）

白名單是「客戶可以跟哪些 leader」的唯一合法來源，也是 filet-api 被打穿時**唯一**
還擋得住「把 follower 指向惡意 leader」的東西（威脅模型見
`src/spark/filet/leaders.py` 檔頭）。repo 內**刻意不附**真實的 `leaders.json`
（它是營運資料，不是程式碼），所以這步不做的話：

- 任何帶 `--leader` 的 activate 會直接 `SystemExit`（白名單檔不存在 → 空清單 → 全拒）
- env 回退路徑會走「白名單檔不存在」的向後相容豁免——**這道防線等於沒啟用**

> ⭐⭐⭐ **路徑本身是必填、無預設、必須絕對路徑**（2026-07-20，同一失敗模式的第三次）
>
> `FILET_LEADERS_PATH` 有**五個**消費端，各自推導一次路徑：
>
> | 消費端 | 讀它決定什麼 | 宣告在哪 |
> |---|---|---|
> | `filet-api` | 客戶**能選誰**（目錄頁／選 leader） | `filet-api.service` |
> | `filet-follower@` | 已在跟的人**還能不能繼續**（每輪二次驗證） | `filet-follower@.service` |
> | `filet-leaderboard` | 每日快照**抓誰** | `filet-leaderboard.service` |
> | `filet-perf-series` | 12 小時序列**抓誰**（無法回填） | `filet-perf-series.service` |
> | `filet_activate` CLI | 管理端**核可誰**（硬閘） | `--leaders` 或執行時的 env |
>
> 前兩個實例是 `FILET_EXCHANGE_DIR`（§5.5.1）與 `FILET_STATE_BASE`（§5.5.2），修法相同：
> **拿掉隱含預設，漏設的那一邊直接起不來**。2026-07-20 之前 `filet-api` 沒有宣告這個
> 變數卻能正確運作——因為程式的預設值錨在 repo 根，而它的 `WorkingDirectory` 恰好也是
> repo 根。**那是巧合不是強制**：白名單一搬家（或改 `WorkingDirectory`），API 與引擎就
>讀不同的白名單，而危險方向是 **fail-open**——管理端在引擎那份撤銷了一個 leader，
> 目錄頁仍列著他、客戶仍選得到、activate 仍放行。現在漏設一律拒絕啟動。
>
> 相對路徑同樣被拒：引擎的 CWD 由 systemd 釘死，管理端跑 CLI 的 CWD 是他當下所在——
> 同一個相對路徑在兩邊指向不同的檔，症狀一樣是下架無聲失效。
>
> 四個 unit 值一致的驗收指令見 **§5.7 驗收 4**；activate CLI 的用法見 **§5.6**。

```bash
# 目錄與檔案：owner 必須是 root，且 filet-api 寫不到（承重點，見 §2 權限表）
sudo mkdir -p /opt/filet/spark/var/filet
sudo chown root:root /opt/filet/spark/var/filet
sudo chmod 755 /opt/filet/spark/var/filet

# 以範本起手，改成真實 leader（範本內含兩個旗標的用法說明）
sudo cp /opt/filet/spark/deploy/leaders.json.example \
        /opt/filet/spark/var/filet/leaders.json
sudo vi /opt/filet/spark/var/filet/leaders.json   # 換掉三筆範例位址與名稱

sudo chown root:root /opt/filet/spark/var/filet/leaders.json
sudo chmod 644 /opt/filet/spark/var/filet/leaders.json

# 驗收 1：JSON 合法（格式壞掉會讓引擎與 activate 一起 fail-fast）
python3 -m json.tool /opt/filet/spark/var/filet/leaders.json > /dev/null && echo "JSON OK"

# 驗收 2：權限正確——filet-api 讀得到、寫不到
sudo -u filet-api test -r /opt/filet/spark/var/filet/leaders.json && echo "api 可讀 OK"
sudo -u filet-api test -w /opt/filet/spark/var/filet/leaders.json \
  && echo "★ 危險：filet-api 可寫，白名單防線失效！" || echo "api 不可寫 OK"
```

#### 下架一個 leader 時：`enabled` 還是 `accepting_new`？

**選錯的代價是雙向的**（該止血的沒止血／不該平倉的付了平倉成本），所以先問一句：
**「正在跟他的客戶，現在該不該立刻出場？」**

| 情境 | 用哪個 | 對**正在跟**的 follower 的後果 |
|---|---|---|
| 帳號被盜、開始對敲、策略失控、任何需要**立刻止血** | `"enabled": false` | ⭐ **受控收尾**：停止開新倉 → 撤單 → reduce-only 全平 → 鎖死 kill switch。有真實 taker 成本，**re-arm 需人工刪 ARM 檔** |
| 名額滿、策略調整中、準備退場等**例行下架** | `"accepting_new": false` | **完全不受影響**，繼續正常跟單 |

```bash
# 改完一律重驗 JSON——白名單壞掉會讓引擎 fail-fast（這是刻意的，但要知道）
python3 -m json.tool /opt/filet/spark/var/filet/leaders.json > /dev/null && echo "JSON OK"
```

- ⚠️⚠️ **「把條目整筆刪掉 ＝ `enabled: false`」只在該位址不在 user registry 時成立**
  （2026-07-27 Finding 2）。引擎驗的是**合併清單**（精選優先、缺的由
  `user_leaders.json` 遞補），所以同一位址兩檔都有時，刪掉精選那筆只是把 registry 那筆
  `enabled: true` 放出來——`is_still_permitted` 從 false 翻回 **true，撤銷靜默失效**，
  而你手上唯一的回饋是「我已經把他刪掉了」。**唯一恆定有效的撤銷 ＝ 確保精選檔裡存在
  一筆 `enabled: false` 的條目**（見下一節的 CLI）。例行下架同樣不要刪條目，改
  `accepting_new`——條目保留也才有歷史可查。
- 改動**不需要重啟 follower**：引擎每個 cycle 重讀白名單，最遲下一輪生效。
- `enabled: false` 之後請確認收尾真的發生了（別停在「我已下架＝已止血」的假設上）：

```bash
sudo journalctl -u 'filet-follower@*' --since '10 min ago' | grep -i '撤銷\|leader_revoked'
ls -l /opt/filet/state/*/var/copytrade/killswitch.tripped   # 收尾完成的 ARM 檔
```

#### ⚠️ 2026-08-29 起：白名單條目**未知欄位拒載**（編輯前先讀這段）

改版（Task 5）把 loader 從「未列舉的鍵靜默略過」改為「鍵集合必須是已知欄位子集，
否則整檔拒載」——防展示欄位拼字錯誤靜默失效（`taglne` 過去會被無聲吞掉）。這改變
了編輯 prod `leaders.json` 的風險形狀：**多打一個沒人認識的鍵＝引擎與 activate CLI
一起 fail-fast 停下**（方向刻意如此，但要知道）。目前合法欄位：
`address / name / description / enabled / accepting_new / kind`＋展示欄位
`slug / tagline / featured / min_notional_usd / max_leverage`（registry 檔另加
`source / added_by`）。`slug` 全檔不得重複（同樣 fail-fast）。改完照舊
`python -m json.tool` 驗一次再存，並確認引擎下一輪心跳正常。

#### `max_leverage` 展示欄位（可選；2026-08-28 Task 15b 起也是引擎層事實）

`leaders.json` 每筆條目可選填 `"max_leverage": "<字串數字>"`（Task 5 引入，原本純
展示——策略卡「槓桿 ≤ Nx」chip）。**Task 15b 起**，auto-activate watcher 建 follower
env 時會依它注入 `COPY_MAX_TARGET_LEVERAGE`（`scripts/filet_auto_activate._resolve_leverage_cap`）：

- `kind` 為 `vault` 且有 `max_leverage`：取與 vault 保護常數（20）**較嚴者**
  （`min(20, max_leverage)`），絕不放寬 vault 保護。
- `kind` 非 vault 且有 `max_leverage`：直接注入該值（過去 standard leader 從不注入
  這個鍵，這是新行為）。
- 未填 `max_leverage`：不注入，沿用引擎自身預設（0＝不強制）。

⚠️ **只影響新啟用的 follower**（`_ensure_env_file` 不覆寫既有 env）：改一筆
`max_leverage` 不會回頭改動已在跑的引擎，需要營運端手動更新該 follower 的 env 檔並
重啟（同其餘 env 變更的既有慣例）。填入非數字字串會被 watcher 忽略（log 一則
warning，不整輪 fail-closed——這是策展資料的手誤，不比照 SPARK_*/範本佔位符的
fail-closed 力度）。

#### vault leader 上架前置檢查（2026-07-31）

vault 地址可以直接當 leader 跟單，是因為 vault 的 `accountValue` 可當 sizing 分母
（TVL 100% 躺在 perp 帳戶）——這條 basis **只對單一 vault（Ultron）實測成立**，而
equity basis 是「錢包形態專屬」的性質（工程原則 1，事故 #3），所以**每一隻新 vault
上架前都必須重驗**，不得沿用舊結論。上架三步驟：

**步驟 1：跑 preflight，六項全 PASS 才往下走**（唯讀，不寫任何東西）：

```bash
cd /opt/filet/spark
sudo -u ubuntu SPARK_NETWORK=mainnet .venv/bin/python -m scripts.vault_preflight <vault_addr>
# 六項全 PASS → exit 0；任一 FAIL → exit 1（不要帶著 FAIL 上架）
```

> ⚠️ 用 `.venv/bin/python` 直跑、**不要用 `uv run`**（2026-07-31 實機部署發現）：
> 部署後程式碼樹是 root 所有（§3.2 安全邊界），`uv run` 會想重建 editable 安裝
> → 對 `.venv` 寫入 → Permission denied。服務本身就是用 `.venv/bin/python` 起的，
> preflight 照同一條路走。

| 檢查 | 驗什麼 | FAIL 代表什麼 |
|---|---|---|
| `is-vault` | vaultDetails 非空且含 name | 位址根本不是 vault，別上 |
| `perp-resident-tvl` | `withdrawable == maxDistributable`（截斷級容差） | TVL 有一部分躺在引擎看不到的桶，accountValue 不能當 sizing 分母 |
| `flow-neutral-pnl` | \|ΔAV − Δpnl − 淨流量\| ≤ max($1, 0.01%×AV)（month 窗同源） | 出入金污染 pnl 序列，流量中性化的恆等式假設不成立 |
| `no-spot-pollution` | month 與 perpMonth 的 pnl 終值一致 | pnl 有 spot 來源，「每桶恰好算一次」前提破功 |
| `flow-stats` | 資訊性、恆 PASS；單筆流量 >8% TVL 印 WARN | （不 FAIL）大額進出會放大 sizing 抖動，人工看一眼規模感 |
| `ledger-type-whitelist` | delta type 全在四型別白名單內 | 出現無法計號的未知流量型別，恆等式基礎不成立，需人工研判 |

**步驟 2：白名單條目加 `"kind": "vault"`**（其餘欄位照舊）：

```json
{ "address": "0x…", "name": "…", "enabled": true, "accepting_new": true,
  "kind": "vault" }
```

缺 `kind` 欄位＝`standard`（既有條目全部不用動）；拼錯值（如 `"Vault"`、`"yolo"`）
loader 會 **fail-fast 拒載整個檔**——這是保護不是 bug：白名單壞掉的方向必須是全拒，
不是靜默降級成 standard。改完照常 `python3 -m json.tool` 驗一次。

**步驟 3：不用手動配任何 env**——保護是自動的、雙層的：

- watcher 對「選了 vault leader」的新 follower 自動注入兩鍵：
  `COPY_MAX_TARGET_LEVERAGE=20` 與 `COPY_LEADER_FLOW_NEUTRALIZATION=true`；
- 引擎層每輪按本輪解析到的 leader `kind` 自衛（`apply_vault_policy`）——
  運行中經簽章換手到 vault（watcher 不重寫 env 的路徑）也有保護。

> ⚠️⚠️ **升級既有機器**（照 §5.6a-1 同一模式）：`/etc/filet/follower.env.template`
> **不得**含 `COPY_MAX_TARGET_LEVERAGE` 或 `COPY_LEADER_FLOW_NEUTRALIZATION` 兩行——
> 這兩鍵自 2026-07-31 起是 watcher-owned（列入 `GENERATED_KEYS`），範本裡出現任何
> 一個 → watcher 每輪範本 pre-flight 直接 `SystemExit`，**該機器整輪不會啟用任何人**
> （fail-closed）。驗收：
>
> ```bash
> sudo grep -cE '^(COPY_MAX_TARGET_LEVERAGE|COPY_LEADER_FLOW_NEUTRALIZATION)=' \
>   /etc/filet/follower.env.template   # 預期：0
> ```

> ⭐ **交叉註記——自訂 leader 路徑（§5.5.3 user registry）已支援自動偵測**
> （2026-07-31 第二批；原「registry 條目一律 standard、vault 只能走精選白名單上架」
> 的限制已解除）：owner 在 `/leaders` 頁自行輸入 vault 地址時，filet-api 以
> vaultDetails 驗身自動判 `kind: "vault"` 寫進 registry 條目，watcher／引擎按
> 同一套 kind 機制注入雙層保護（20x 帽＋流量中性化）。准入同時跑六項 preflight
> 同款檢查，但模式是 **advisory，不是閘門**：任一 FAIL 都**不擋用戶**（用戶可能
> 已繼續跟單），只發 TG critical＋log。**operator 收到 advisory FAIL 告警時必須
> 人工核對該 vault**：跑本節步驟 1 的 `scripts.vault_preflight` 復驗，FAIL 屬實
> 就按下一節的 `revoke_leader.py` 撤銷。告警通道＝ §5.3 表尾的
> `FILET_API_TG_BOT_TOKEN`／`FILET_API_TG_CHAT_ID`（缺鍵＝log-only，
> 告警只進 journal——上線機器建議兩鍵都設好）。
>
> ⭐ **升級既有機器的一次性 backfill**（2026-07-31 第二批）：本功能上線**前**寫入
> registry 的條目全是 `kind: "standard"`——其中若有 vault 地址，雙層保護不會生效。
> 升級後跑一次回填（探測每個 registry 位址的 vaultDetails、是 vault 才補寫
> `kind: "vault"`；冪等，重跑零改動；部分失敗以非零退出碼收尾）：
>
> ```bash
> cd /opt/filet/spark
> # 先 dry-run 看會改哪些條目（只印不寫）
> sudo -u ubuntu .venv/bin/python -m scripts.backfill_leader_kinds \
>   --registry <FILET_EXCHANGE_DIR>/user_leaders.json --dry-run
> # 確認清單無誤後實跑（<FILET_EXCHANGE_DIR> ＝ unit 檔的實際值，
> # repo 版為 /var/lib/filet-exchange）
> sudo -u ubuntu .venv/bin/python -m scripts.backfill_leader_kinds \
>   --registry <FILET_EXCHANGE_DIR>/user_leaders.json
> ```

#### ⭐⭐ 安全撤銷一律跑 `scripts/revoke_leader.py`（不要手改、不要刪條目）

撤銷要同時對付兩個檔（精選白名單 ＋ user registry），而做錯的方向全是 **fail-open**：
刪精選條目 → registry 遞補（撤銷失效）；只改 registry → 精選那筆優先（撤銷無效）；
手編 registry 弄丟 `added_by` → 載入 fail-fast，引擎判 transient ⇒ **沿用上一個
leader 繼續跟**。所以不要靠記性拼步驟——這支 CLI 冪等地做完全部三件事，並且
**自己重載兩個檔、合併、斷言 `is_still_permitted` 為 false**，任何一步不成立就非零退出：

```bash
cd /opt/filet/spark
sudo ./.venv/bin/python -m scripts.revoke_leader <leader 位址> \
  --leaders  /opt/filet/spark/var/filet/leaders.json \
  --registry /var/lib/filet-exchange/user_leaders.json
# 成功時最後一行印：✅ 自我驗收：重載兩檔合併後 is_still_permitted(0x…) = False
# 失敗一律非零退出（$? != 0）——沒看到那行就是**還沒撤銷**，不要停在這裡。
```

它做的事：精選檔把該位址設 `enabled:false`（不存在就補一筆撤銷用條目，`name` 標
`REVOKED`）→ registry 有同位址時一併 `enabled:false`（取 API 寫端**同一把 flock**，
所以不會被下一次 API 寫入無聲蓋掉）→ 重載驗收。重跑安全（冪等，第二次不動任何位元組）。

> ⚠️ 撤銷的是**白名單狀態**，不是「已止血」。跑完仍要用上面那兩條指令確認引擎真的
> 收尾了（journalctl 撤銷字樣 ＋ `killswitch.tripped` ARM 檔）。

#### 成本熔斷器的狀態檔 `cost_breaker.json`（在哪、什麼時候清）

換手率熔斷器（成交名目 ÷ perp 權益，滾動 24h）唯一的持久狀態，**刻意不是帳本**：
只存「觸發事件的時間戳」與「上一輪是否處於觸發狀態」。換手率本身每輪從交易所的
fills 完全重算，所以這個檔遺失**不影響主閘**（停開新倉），只會讓累犯計數歸零。

| 項目 | 內容 |
|---|---|
| 路徑 | `/opt/filet/state/<account_id>/var/copytrade/cost_breaker.json` |
| 自動清除 | **只有 `killswitch.trip()` 會清**（`trip` 內呼叫 `reset_log`，與 `reset_samples` 同一個「已由人接手」的重置點）。人工 re-arm 刪 ARM 檔**不會**清它——清除發生在 trip 當下，不是 re-arm 當下 |
| 自然出窗 | 觸發記錄逾 24h 會在下一輪 `_prune` 時自動丟棄（不需要人工介入） |

```bash
# 看某個 follower 目前的觸發歷史（breaches = 各次觸發的 epoch 秒、active = 上輪是否觸發中）
sudo cat /opt/filet/state/<account_id>/var/copytrade/cost_breaker.json
```

> ⚠️ **`flatten_on_breach=False` 時會停滿 24h，而且沒有 ARM 檔可刪**——這是這一節
> 存在的理由。成本熔斷累犯升級（滾動 24h 內觸發達 `cost_breach_escalate_count` 次）
> 會**比照回撤路徑尊重 `flatten_on_breach`**：關掉時引擎**不 trip**，於是
> **不強制平倉、不鎖死交易、也不清 `cost_breaker.json`**，但每一輪仍然 `return`
> 在升級判定處（停止所有交易動作）。結果是引擎會**持續停到最舊的那筆觸發記錄
> 自然出窗為止（最長 24h）**，而操作者手上**沒有 ARM 檔可以刪**——`flatten_on_breach=True`
> 時那條「刪 ARM 檔 re-arm」的復原路徑在這裡不存在。
>
> 此情境下唯一的留痕是 `cost_escalate_no_flatten` 這則 critical 告警（明載
> 「既有部位仍在市場上，請人工處置」）。若確認已人工處置、要讓引擎**立刻**恢復：
>
> ```bash
> # 停服務 → 刪狀態檔 → 起服務（刪檔等同人工 re-arm；引擎不會在執行中重讀被刪的檔）
> sudo systemctl stop filet-follower@<account_id>
> sudo rm -f /opt/filet/state/<account_id>/var/copytrade/cost_breaker.json
> sudo systemctl start filet-follower@<account_id>
> ```
>
> ⚠️ 刪檔前先確認**造成觸發的原因已經處理掉**（leader 是不是還在高頻對敲？）。
> 清掉的是「我方的判定歷史」，不是磨損本身——原因還在的話下一輪就會再度觸發，
> 而累犯計數已被你歸零，等於把保護往後推遲了一輪。

#### 成本熔斷：實測紀錄與 per-account 停用方式

**2026-07-28 實盤實測成功**：帳號 `fbac652a…3662` 觸發主閘後，引擎持續跳過 BTC
進場掛單並發出 `[成本熔斷] 停止開新倉中` 告警（dedup 抑制重複），reduce-only
掛單不受影響——與設計行為一致。

要對單一帳號**整個停用**熔斷（設計者指定的合法關法，不是後門）：在
`/etc/filet/followers/<account_id>.env` 加兩行（**缺一項仍視為啟用**），然後重啟：

```bash
COPY_COST_MAX_TURNOVER_24H=0
COPY_COST_MAX_FILLS_24H=0
# 設定不熱載入，必須重啟才生效
sudo systemctl restart filet-follower@<account_id>
```

停用後 `is_enabled()` 為 False：不查 fills、不讀寫 `cost_breaker.json`、不再告警，
主閘「停開新倉」立即解除（狀態檔可留著不刪，停用期間它是死資料）。
驗證方式：重啟後 `cost_breaker.json` 的 mtime 凍結、`equity_samples.json` 照常
每輪更新、journal 無「成本熔斷」字樣，且交易所 open orders 出現非 reduce-only 進場單。
（2026-07-28 已對 `fbac652a…3662` 依此程序停用並逐項驗證通過。）

### 5.5.1 ⭐⭐ 建立換 leader 交換目錄（不做這步，客戶按「換 leader」永遠不會生效）

> 編號用 `5.5.1` 是刻意的插入步驟——它必須排在 §5.4 拉起服務**之前**做完，
> 但不重編後面的章節號（避免程式碼裡的 §5.6 引用失效）。

客戶簽章的換 leader 記錄是 **filet-api 寫、引擎讀** 的**共享**產物，它有自己的目錄。

**為什麼不能跟 `pending.json` 同住 `/var/lib/filet-api`**（2026-07-19 opus 審查 C3，
上線前抓到）：`pending.json` 是 **API 私有**產物（含活化前的客戶資料，只有 filet-api
該讀得到），而變更記錄必須讓 **filet-engine** 讀得到。一個目錄的權限**滿足不了這兩個
相反的要求**，於是舊設計實際跑出來的結果是：API 寫 `/var/lib/filet-api/leader_changes.json`、
引擎讀 repo 內的 `var/filet/leader_changes.json`——**兩個進程根本在讀寫不同的檔案**，
換 leader 功能完全不通，而 API 仍回客戶「於引擎的下一個 cycle 生效」。

| 路徑 | owner:group | mode | 建立方式 | 用途 |
|---|---|---|---|---|
| `/var/lib/filet-exchange` | **`filet-api:filet-engine`** | **`0750`** | 手動 mkdir（本節） | ⭐ **api→engine** 通道：客戶簽章的共享記錄 `leader_changes.json`（換 leader）＋ `capital_settings.json`（資金設定）＋ `risk_settings.json`／`risk_unlock.json`（風控門檻與解除熔斷，2026-07-30）。owner 寫、group 讀、other 無 |
| `/var/lib/filet-exchange/engine/` | **`filet-engine:filet-api`** | **`0750`** | 手動 mkdir（本節） | ⭐ **engine→api** 通道（**owner/group 剛好對調**）：引擎發布的健康心跳 `engine/health/<account_id>.json`。引擎寫、API 讀 |
| `/var/lib/filet-exchange/engine/health/` | **`filet-engine:filet-api`** | **`0750`** | 手動 mkdir（本節，2026-07-19 補） | 心跳檔實際落點。⭐ **不要倚賴引擎自建**——它建得出來，但會是 `filet-engine:filet-engine` ＋ umask 決定的 mode（通常 0755，比設計意圖寬），理由見本節下方 |

> 四份客戶簽章記錄**刻意分開四個檔**（不是同一個檔多幾個欄位）：讀者是四個獨立的
> 套用器，共用一個檔會讓其中一方的格式問題連坐其他方——而這幾件事各自都能造成
> 資金損失，不該共命運（`src/spark/filet/capital_settings.py` 檔頭）。風控門檻與
> 解除熔斷再分兩檔的理由是**時效語意相反**（持續意圖 vs 一次性動作，
> `src/spark/filet/risk_settings.py` 檔頭）。四者同目錄、同權限拓撲，所以本節的
> 建立與驗收步驟**一次涵蓋全部**。

**⭐⭐ 兩個單向通道，沒有任何雙向可寫的路徑**（`src/spark/filet/engine_health.py` 檔頭）：

```
/var/lib/filet-exchange/              filet-api:filet-engine  0750   ← api→engine
├── leader_changes.json                                              （API 寫、引擎讀）
├── capital_settings.json
├── risk_settings.json                                               （風控門檻，持續意圖）
├── risk_unlock.json                                                 （解除熔斷，一次性）
└── engine/                           filet-engine:filet-api  0750   ← engine→api
    └── health/                                                      （引擎寫、API 讀）
        └── <account_id>.json
```

- 根目錄的 owner 仍是 `filet-api`：引擎對它**沒有寫權**，被打穿的引擎改寫不了客戶
  簽章記錄。
- 子目錄 `engine/` 的 owner/group **對調**：引擎能寫這一格、API 只能讀；API 對它
  沒有寫權。所以「引擎可寫」的範圍恰好是它要發布的那一格，不是整個交換目錄。
- `deploy/filet-follower@.service` 對稱地**只**把 `engine/` 列入 `ReadWritePaths`
  （根目錄不列入）。
- ⚠️ **子目錄必須人工建立**：引擎對根目錄無寫權，`mkdir` 會失敗。這是刻意的——
  「引擎能寫什麼」是部署決定，不是引擎自己決定的事。漏建的症狀是**心跳寫不出去、
  但跟單照常**（可觀測性不得中斷被觀測的系統），面板上會看到 `heartbeat_status`
  由 `missing` 轉成 `stale`。

```bash
sudo mkdir -p /var/lib/filet-exchange
sudo chown filet-api:filet-engine /var/lib/filet-exchange
sudo chmod 0750 /var/lib/filet-exchange

# ⭐ engine→api 子通道（健康心跳）。owner/group 與上面**剛好對調**——這一行寫反
# 的話，引擎寫不進去（心跳永遠 missing）或 API 讀不到（面板永遠未知）。
sudo mkdir -p /var/lib/filet-exchange/engine
sudo chown filet-engine:filet-api /var/lib/filet-exchange/engine
sudo chmod 0750 /var/lib/filet-exchange/engine

# ⭐ health/ 這一層也要人工建（2026-07-19 實機重新部署發現——原文件漏了這三行）
sudo mkdir -p /var/lib/filet-exchange/engine/health
sudo chown filet-engine:filet-api /var/lib/filet-exchange/engine/health
sudo chmod 0750 /var/lib/filet-exchange/engine/health
```

**為什麼 `health/` 不能倚賴引擎自建**：引擎的 `write_heartbeat` 確實會
`p.parent.mkdir(parents=True, exist_ok=True)`（`src/spark/filet/engine_health.py:217`），
所以漏建**不會**壞掉功能——這正是它危險的地方：**它會安靜地成功，但建出來的權限比
設計意圖寬**。引擎自建的結果是 `filet-engine:filet-engine`、mode 取決於當下的 umask
（預設 022 → `0755`）：

- group 錯成 `filet-engine`：filet-api 讀得到心跳**不是**靠群組，而是靠 `other` 的
  `r-x` 位元——等於這一格對系統上**所有**帳號開放，而不是只對 API。
- 哪天有人把服務的 umask 收緊（或加 `UMask=0077`），`other` 位元消失，**面板會在
  沒有任何人改過部署的情況下突然全部變成 `missing`**——而根因藏在一次 umask 變更裡。

人工建立讓這一格的權限是**部署決定**，跟上面 `engine/` 的理由一致：「引擎能寫什麼、
誰讀得到」不該是引擎自己（或 umask）決定的事。

**兩個 unit 都必須宣告 `FILET_EXCHANGE_DIR`**（`deploy/filet-api.service` 與
`deploy/filet-follower@.service` 已內建，值必須逐字元相同）：

```ini
Environment=FILET_EXCHANGE_DIR=/var/lib/filet-exchange
```

⭐ **半邊漏設會拒絕啟動，不會靜默失效**：這個變數**沒有預設值**。API 漏設 →
`ApiConfig.from_env` 拒絕啟動；引擎漏設 → `require_exchange_dir` 拒絕啟動
（unit 進 `failed`，是可監控的狀態）。「起不來」刻意優先於「起來了但功能靜默失效」
——後者可能好幾天沒人發現，而期間客戶每一次換 leader 都石沉大海。

#### 驗收（八條都要跑，缺一條就沒證明打通）

```bash
# ── 驗收 0：三層目錄的 owner/group/mode 逐層正確 ──
# ⚠️ 必須 sudo（2026-07-19 實機重新部署發現）：根目錄是 0750 且 other 無權，
# ubuntu 既不是 owner（filet-api）也不在 group（filet-engine），連 traverse 都不行——
# 不加 sudo 的 `ls -ld` 會在後兩層直接 Permission denied，看起來像「目錄沒建」。
sudo ls -ld /var/lib/filet-exchange \
            /var/lib/filet-exchange/engine \
            /var/lib/filet-exchange/engine/health
# 預期（逐行）：
#   drwxr-x--- ... filet-api    filet-engine  /var/lib/filet-exchange
#   drwxr-x--- ... filet-engine filet-api     /var/lib/filet-exchange/engine
#   drwxr-x--- ... filet-engine filet-api     /var/lib/filet-exchange/engine/health
# ⭐ 第 2、3 行的 owner/group 相對第 1 行是**對調**的；三行的 mode 都必須是 drwxr-x---。
# health 那行若是 filet-engine filet-engine 或 drwxr-xr-x，代表它是引擎自建的，
# 照上面三行指令重設一次（引擎下個 cycle 不會再改它）。

# ── api→engine 通道（根目錄）──
# 驗收 1：filet-api 寫得進去
sudo -u filet-api touch /var/lib/filet-exchange/.probe \
  && echo "api 可寫 OK" || echo "★ 失敗：api 寫不進，換 leader 記錄永遠落不了地"

# 驗收 2：filet-engine 讀得到（同一個檔，不是同名的另一個檔）
sudo -u filet-engine test -r /var/lib/filet-exchange/.probe \
  && echo "engine 可讀 OK" || echo "★ 失敗：引擎讀不到，客戶按了永遠不生效"

# 驗收 3：filet-engine 寫**不**進去（方向單向；寫得進代表 mode/group 給錯了）
sudo -u filet-engine touch /var/lib/filet-exchange/.engine-probe \
  && echo "★ 危險：引擎可寫，單向性失效！" || echo "engine 不可寫 OK"

sudo rm -f /var/lib/filet-exchange/.probe

# ── engine→api 通道（engine/ 子目錄，方向相反）──
# 驗收 3a：filet-engine 寫得進子目錄（心跳落點）
sudo -u filet-engine touch /var/lib/filet-exchange/engine/.probe \
  && echo "engine 可寫子通道 OK" || echo "★ 失敗：心跳寫不出去，面板永遠未知"

# 驗收 3b：filet-api 讀得到（不讀就沒有面板）
sudo -u filet-api test -r /var/lib/filet-exchange/engine/.probe \
  && echo "api 可讀子通道 OK" || echo "★ 失敗：面板讀不到心跳"

# 驗收 3c：filet-api 寫**不**進子通道（反向單向性；寫得進代表 owner/group 給反了）
sudo -u filet-api touch /var/lib/filet-exchange/engine/.api-probe \
  && echo "★ 危險：api 可寫子通道，單向性失效！" || echo "api 不可寫子通道 OK"

sudo rm -f /var/lib/filet-exchange/engine/.probe

# 驗收 4：兩個 unit 宣告的值真的相同（打錯字是本節唯一擋不住的殘餘風險）
# ⚠️ 兩行都要 --value（2026-07-19 實機重新部署發現）：沒有它，`systemctl show -p Environment`
#    輸出的**第一個** token 會帶著 `Environment=` 屬性前綴。這裡是逐字元比對兩行輸出，
#    只要其中一邊的 FILET_EXCHANGE_DIR 剛好排在該 unit 的第一個，兩行就會長得不一樣，
#    在**設定完全正確**的機器上誤報成不一致。理由詳見 §5.5.2 驗收 2 的方框。
systemctl show filet-api.service -p Environment --value | tr ' ' '\n' | grep FILET_EXCHANGE_DIR
systemctl show 'filet-follower@probe.service' -p Environment --value \
  | tr ' ' '\n' | grep FILET_EXCHANGE_DIR
```

> ⚠️ **實例名不可省略，但也不必是真實帳號**（2026-07-20 修正）。上面第二行原本寫
> `filet-follower@<account_id>.service`，在**還沒有任何 follower 的機器上跑不出東西**
> ——而那正是首次部署時的狀態，也就是這條驗收最該被跑的時候。模板 unit 本身
> （`filet-follower@.service`，`@` 後面空的）同樣問不出值：systemd 要有具體實例才能
> 展開 `%i`。
>
> 解法是給一個**合成實例名**（這裡用 `probe`）：`%i` 對任意名字都會展開，unit 不必
> 啟動、帳號不必存在、不會建立任何東西。`FILET_EXCHANGE_DIR` 的值本來就與實例名無關
> （不含 `%i`），所以拿 `probe` 問到的就是真實 follower 會拿到的值。
> 同一個技巧在 §5.5.2 驗收 2（那裡用 `synthetic-check-0001`）與 §5.7 驗收 4 都用得上。

> 「兩邊都設了但**值不同**」是唯一擋不住的一格（兩個進程各看各的 env，沒有共同的
> 仲裁者）。驗收 4 是人工比對；長期由 `scripts/filet_daily_report.py` 的
> 「已寫入但未被套用」對帳告警接住——記錄落地超過 30 分鐘而引擎帳本沒有對應的
> redeemed nonce 就告警，那涵蓋路徑不通、權限錯、引擎沒跑整類失敗。

---

### 5.5.2 ⭐⭐ 宣告 `FILET_STATE_BASE`（不做這步，filet-api 會拒絕啟動）

換 leader 的交換目錄（§5.5.1）是「同一條路徑、兩個 unit 各推導一次」的**第一個**
實例。狀態根是**第二個**，而且它壞掉的方式更安靜：

| | 引擎（`filet-follower@.service`） | API（`filet-api.service`） |
|---|---|---|
| 變數 | `FILET_STATE_DIR=/opt/filet/state/%i` | `FILET_STATE_BASE=/opt/filet/state` |
| 用途 | ARM 檔／equity 樣本／`alerts.log`／兩份帳本的落點 | 健康面板與 skipped 小額的**讀**取根 |

`%i` ＝ systemd 實例名 ＝ `account_id`，所以兩者的關係是
**`<FILET_STATE_BASE>/<account_id>` 必須逐字元等於 `FILET_STATE_DIR`**。

```ini
# deploy/filet-api.service（已內建）
Environment=FILET_STATE_BASE=/opt/filet/state
```

⭐ **這個變數沒有預設值，漏設會拒絕啟動**（`ApiConfig.from_env` 的 `required` 清單，
與 `FILET_EXCHANGE_DIR` 同一個處理）。2026-07-19 之前它有一個隱含預設
`/opt/filet/state`，於是**設錯或漏設的症狀是靜默的**：API 去讀一個引擎根本沒在寫的
目錄 → 每個 follower 的狀態根都是 `absent` → 而面板當時把 `absent` 讀成
「沒有 ARM 檔＝kill switch 未觸發」，並以「已知」上呈。也就是說：**引擎已經熔斷、
部位已經被平掉的當下，面板會告訴管理員一切正常。**

修法有兩層，兩層都要（缺一層就只是換一種方式謊報）：
1. **擋源頭**：本變數升為必填，漏設直接起不來（本節）。
2. **面板不再自作主張**：`absent` 與 `unreadable` 一視同仁——kill switch 與告警數
   一律交給引擎發布的心跳（§5.6），只有「心跳新鮮且明說未觸發」才敢顯示未觸發。
   心跳來自引擎**自己的**狀態根，那一份路徑不可能弄錯。

#### 驗收（三條都要跑）

```bash
# ── 驗收 1：API 端宣告了這個變數（沒宣告的話服務根本起不來，見驗收 3）──
systemctl show filet-api.service -p Environment --value | tr ' ' '\n' | grep FILET_STATE_BASE
# 預期：FILET_STATE_BASE=/opt/filet/state

# ── 驗收 2：⭐ 兩個 unit 拼出來的是**同一個目錄**（本節唯一真正重要的一條）──
# 取兩邊的值自己算一次，不要用眼睛比對——差一個尾斜線或大小寫都看不出來。
# ⚠️ 兩個 systemctl show 的 --value 不可省略（2026-07-19 實機重新部署發現）——見下方方框。
# ACCT 用真實 account id；這台機器還沒有 follower 的話見下方「零 follower 的機器」。
ACCT=<account_id>
BASE="$(systemctl show filet-api.service -p Environment --value | tr ' ' '\n' \
        | sed -n 's/^FILET_STATE_BASE=//p')"
DIR="$(systemctl show "filet-follower@${ACCT}.service" -p Environment --value | tr ' ' '\n' \
       | sed -n 's/^FILET_STATE_DIR=//p')"
# 先確認兩個值都抓到了——空值代表指令本身有問題，不是設定有問題
[ -n "$BASE" ] && [ -n "$DIR" ] \
  || echo "★ BASE 或 DIR 抓不到值（BASE='$BASE' DIR='$DIR'）——先查指令，別急著改 unit"
[ "$(realpath -m "$BASE/$ACCT")" = "$(realpath -m "$DIR")" ] \
  && echo "狀態根一致 OK: $DIR" \
  || echo "★ 失敗：API 讀 $BASE/$ACCT，引擎寫 $DIR —— 面板會把每一列讀成 absent"

# ── 驗收 3：漏設就起不來（fail-closed，非破壞性：只在子 shell 裡試跑）──
sudo -u filet-api env -u FILET_STATE_BASE \
  /opt/filet/spark/.venv/bin/python -c \
  'from spark.publicapi.config import ApiConfig; ApiConfig.from_env()' 2>&1 \
  | grep -q FILET_STATE_BASE \
  && echo "漏設拒絕啟動 OK" || echo "★ 失敗：漏設沒有拒絕啟動，隱含預設值又回來了"
```

> ⚠️⚠️ **`systemctl show -p Environment` 一定要加 `--value`**（2026-07-19 實機重新部署發現。
> 本節驗收 2 原本沒加，是一個**會在設定正確的機器上誤報失敗**的驗收指令——那比沒有驗收更糟，
> 它會訓練操作者忽略告警。）
>
> 不加 `--value` 時，輸出是 `Environment=VAR1=val1 VAR2=val2 ...`：**只有第一個 token 帶著
> `Environment=` 屬性前綴**。經 `tr ' ' '\n'` 拆行後，第一行變成
> `Environment=FILET_STATE_DIR=/opt/filet/state/%i`，於是錨定在行首的
> `sed -n 's/^FILET_STATE_DIR=//p'` **抓不到**，變數為空，判定失敗。
>
> 而 `FILET_STATE_DIR` 正是 `filet-follower@.service` 的**第一個** `Environment=`——
> 也就是說這條驗收在真實 unit 上必定誤報。舊寫法看起來能用，只是因為對照組
> `FILET_STATE_BASE` 在 `filet-api.service` 裡排在後面（第 9 個），碰巧沒有前綴。
> **這是「靠排序碰巧成立」的脆弱性：任何一次 unit 檔調序都會讓它翻臉**，所以本文件
> 所有解析 `-p Environment` 的地方都統一加了 `--value`，即使目前碰巧不受影響的那幾處
> 也一併加（§5.1a 驗收 3、§5.5.1 驗收 4、§5.7 驗收 4）。
>
> 加上 `--value` 後實測：三組合成 acct 全部一致。

> **零 follower 的機器怎麼跑驗收 2**：`ACCT` 不需要是真實存在的帳號。systemd 對**任意**
> 實例名都會展開 `%i`，`systemctl show 'filet-follower@<任意字串>.service'` 照樣印得出
> 推導後的 `FILET_STATE_DIR`（unit 不必啟動、帳號不必存在）。所以剛部署完、還沒有任何
> follower 的機器，用合成 id 驗證路徑推導即可：
>
> ```bash
> ACCT=synthetic-check-0001    # 合成 id，只為驗證 %i 展開；不會建立任何東西
> ```
>
> 驗的是「BASE 拼 ACCT」與「引擎展開的 DIR」是否逐字元相等，這個關係與 ACCT 取什麼值無關。
> 多跑幾個不同的合成 id（含含連字號、含數字的）更能確認沒有奇怪的展開行為。

> 驗收 2 的 `★` 是**部署當下唯一能抓到路徑漂移的時機**。錯過它之後，這條錯誤不會
> 有任何 log、不會有任何告警，面板上只會看到每個 follower 的 `basis` 都是 `absent`
> ——而那與「客戶剛 activate、引擎還沒跑過」長得一模一樣。心跳（§5.6）是唯一的
> 補救：`basis: heartbeat` 且 `heartbeat_status: ok` 代表面板拿到的是引擎自報的
> 真相，路徑漂移不影響它。**面板上一整排 `absent` ＋ 心跳 `missing` ＝先查這一節。**
>
> ⚠️ **症狀不一定是 `absent`，也可能是 `unreadable`**（2026-07-19 實機重新部署發現）：
> 兩者取決於**權限佈局**，都指向同一個根因，都要查這一節。
> - 路徑指到一個**不存在**的目錄 → `absent`。
> - 路徑存在但 filet-api **讀不到** → `unreadable`。實機的 `/opt/filet/state` 是
>   `0700 filet-engine`（§5.6 刻意不放寬），filet-api 連 traverse 都不行，所以在這台機器上
>   路徑漂移實際看到的是 `unreadable` 而不是 `absent`。
>
> 面板把兩者一視同仁（見上方修法第 2 點），所以**看到哪一個都一樣要查**——
> 不要因為文件寫 `absent` 而在看到 `unreadable` 時以為是別的問題。

---

### 5.5.3 ⭐ 自訂 leader registry（`user_leaders.json`）

客戶在 `/leaders` 頁輸入**任意錢包位址**跟單（非精選清單）時，簽章通過後 filet-api
會把該位址**冪等**寫進一份 user-sourced registry；引擎每輪與精選白名單合併後讀取。
這一節講它的落點、operator 如何撤銷某個 user-sourced leader、以及一個已知的殘餘限制。

> ⚠️ **2026-07-27 裁決**：自訂 leader 的准入**不再**因「鏈上查無 perp 活動」而擋下。
> 客戶可在 leader 尚未進場前先完成配置（preview 回 `exists=false` ＋ 前端警示但放行），
> 位址寫進本 registry，引擎每輪讀它、無部位時不跟、leader 進場後自動開始跟。仍會被擋
> 的只有格式錯、跟單自己、以及 operator 停用/停收（見下方撤銷）。

#### 落點（不必手動建，首次寫入時自動生成）

registry 檔釘在**交換目錄** `FILET_EXCHANGE_DIR`（§5.5.1 的 api→engine 根層通道，
`filet-api:filet-engine 0750`——API 寫、引擎讀），與 `leader_changes.json` 同目錄：

```
$FILET_EXCHANGE_DIR/user_leaders.json          ← registry 本體（API 寫、引擎讀）
$FILET_EXCHANGE_DIR/user_leaders.json.lock     ← flock 互斥用的 sidecar（永不刪除）
$FILET_EXCHANGE_DIR/user_leaders.json.init     ← init-marker（區分「空檔」與「還沒建過」）
```

實機 `FILET_EXCHANGE_DIR` 即 `/var/lib/filet-exchange`（見 §5.5.1）。三個檔都由
`record_user_leader` 首次寫入時自動生成，**不需要**在部署階段手動 mkdir/touch。

> ⚠️ `.lock` sidecar **永不刪除**：unlink＋flock 並存會讓兩個持鎖者各鎖到不同 inode，
> 互斥形同虛設（模組 docstring 明載）。清目錄時不要順手刪它。

#### operator 撤銷某個 user-sourced leader → **跑 CLI，不要手編**

```bash
cd /opt/filet/spark
sudo ./.venv/bin/python -m scripts.revoke_leader <leader 位址> \
  --leaders  /opt/filet/spark/var/filet/leaders.json \
  --registry /var/lib/filet-exchange/user_leaders.json
```

它取**同一把 flock**（`user_leaders.json.lock`）包住 read-modify-write、精選檔補上
承重的 `enabled:false` 條目、最後重載兩檔合併自驗 `is_still_permitted` 為 false，
失敗非零退出。細節與「為什麼刪條目不是撤銷」見 §5.5 的「安全撤銷一律跑
`scripts/revoke_leader.py`」小節。

<details>
<summary>不得已要手編時（CLI 不可用）——<b>先取鎖，且驗收必須用 loader</b></summary>

寫入端以 `flock LOCK_EX` 包住整段 read-modify-write，手編**必須先取同一把鎖**，
否則你的編輯會被下一次 API 寫入拿舊快照無聲蓋掉（撤銷失效）：

```bash
# 以能讀寫該檔的身分（filet-api，或有 sudo 者用 sudo -u filet-api）執行：
sudo -u filet-api flock /var/lib/filet-exchange/user_leaders.json.lock \
  -c "vi /var/lib/filet-exchange/user_leaders.json"
# 在編輯器裡把該 leader 條目的 "enabled" 改成 false，存檔離開。
```

⚠️⚠️ **驗收不可以只驗 `json.load()`**（2026-07-27 Finding 3）：loader 比 JSON 語法
**嚴格**——每筆還必須有 `source: "user"` 與非空 `added_by`（稽核欄位，
`user_leaders._validate_registry_fields`）。手編弄丟 `added_by` 的話，`json.load` 說
OK，實際上 `load_user_leaders` 會 raise → 引擎判成 **transient**（`LeaderResolutionError`）
→ `LeaderWatch.refresh` 沿用上一輪結果 ⇒ **繼續跟那個你以為已經撤銷的 leader**
（雖有 critical 告警，但你已經走人了）。驗收要跑**引擎實際用的那個 loader**，
並且斷言目標條目真的停用了：

```bash
cd /opt/filet/spark
sudo -u filet-api ./.venv/bin/python -c "
from spark.filet.user_leaders import load_user_leaders
refs = load_user_leaders('/var/lib/filet-exchange/user_leaders.json')
target = '<leader 位址小寫>'
hit = [r for r in refs if r.address == target]
assert hit, f'{target} 不在 registry —— 你改到別的位址了'
assert hit[0].enabled is False, f'{target} 仍是 enabled=True —— 撤銷沒生效'
print('registry OK: 條目載入通過且 enabled=False')"
# 非零退出 = 還沒撤銷成功，不要停在這裡。
```

⚠️ 手編**只動 registry 仍不是完整的撤銷**：同位址若也在精選白名單裡，精選那筆優先，
registry 的 `enabled:false` 壓不過它。完整撤銷請回頭跑 CLI。
</details>

> ⭐ 冪等寫入**不覆寫**既有條目，所以停用後客戶即使重選同一位址，也不會把 `enabled`
> 改回 true——這一擋在准入層就把流程擋在寫入路徑之前（reason=`leader_disabled`）。
> 撤銷的是「新客戶經自訂路徑跟隨此位址」，已在跟的 follower 是否收尾另循既有流程。

#### ✅ 探測面 per-session rate limit（已實作，2026-07-27）

`GET /api/leaders/preview`、`GET /api/leaders/select/message`，以及
`POST /api/leaders/select` 的**自訂位址分支**（三者共用同一段准入檢查
`_admit_custom_leader`）需要有效 session，過去**每個 session 無次數上限**，
殘餘兩個枚舉／放大面：

- 有 session 者可反覆 probe 不同位址，探測哪些位址回 `leader_disabled`（＝平台安全
  撤銷清單，治理資訊）；
- 每次 probe 會打一次 Hyperliquid `/info`（clearinghouseState）——對上游是**流量放大**。

**現況**：三處已加 per-session sliding-window 限流（同一個計數器）——每個 session 位址每
**60 秒最多 10 次**，超過回 **429**（`{"detail": "查詢過於頻繁，請稍後再試"}`）。實作
落在 `create_app`（`src/spark/publicapi/app.py`，常數 `PROBE_RATELIMIT_WINDOW_S=60`／
`PROBE_RATELIMIT_MAX=10`）：per-address 存請求時間戳、逐出 >60s 的、計數；狀態
in-memory（per-app，隨進程重啟歸零；多 worker 各自計數，對枚舉緩解仍足夠）；
`threading.Lock` 包住 read-modify（sync 端點跑 threadpool）。

**刻意不套**的兩處：`POST /api/leaders/select` 的**精選分支**（簽章 gated、不打 HL、
不外洩治理資訊）與 `GET /api/leaders` 目錄（走離線每日快照、不打 HL）。

⚠️ 2026-07-27 Finding 1 修補：POST select 的**自訂分支**原本漏掛——它跑
`_admit_custom_leader`（一次 HL `/info` ＋ reason-coded 4xx），所以一個帶垃圾簽章的
迴圈就能無限放大上游流量並枚舉撤銷清單（驗簽在准入**之後**，擋不住它）。限流掛在
准入之前、驗簽之前：429 與准入失敗一樣**不消耗 nonce**（否則一次限流打嗝就作廢客戶
手上的授權）。正常換手每次只花 2 次額度（message ＋ POST），離上限很遠；正常用戶
零感知（沒有人一分鐘查十個位址）。

---

### 5.5.4 ⭐⭐ owner kill switch：暫停／平倉並撤銷（2026-08-28 Task 15）

錢包主人在 `/dashboard` 有兩顆動作按鈕，兩者的信任錨、旗標檔位置、與 operator
的介入方式完全不同——分開記，別混著查。

#### 第一級：暫停跟單（`POST /api/me/pause`，無需簽章）

旗標檔：`$FILET_EXCHANGE_DIR/<user_address 小寫>/pause.json`（**注意路徑鍵是
user_address，不是 account_id**——與換 leader／資金／風控三份記錄的佈局不同，見
`src/spark/filet/pause_flag.py` 檔頭）。內容 `{"paused": bool, "ts": epoch秒, "by": "owner"}`。

- 引擎每輪讀取（`scripts/run_copytrade.cycle()`），套進 `CopySettings.paused`：
  `True` ⇒ 跳過新開倉與加倉，**照常**處理減倉/平倉與既有風控動作（reduce-only
  全平、撤單）——與成本熔斷器共用同一個 `no_new_exposure` 旗標，**不 trip、不寫
  ARM 檔**，純粹是「本輪少做一種動作」。
- 旗標檔**讀取失敗**（IO 錯誤／JSON 壞掉）→ 引擎 fail-safe **視為暫停** ＋
  critical（dedup_key `pause_flag_unreadable`／`pause_flag_malformed`）——查到這則
  告警代表交換目錄的檔案系統或權限有問題，不是客戶主動暫停。
- **人工排查**：

```bash
cat $FILET_EXCHANGE_DIR/<user_address>/pause.json   # 目前的暫停狀態
# state 面板同步反映在 /api/me/dashboard → status.state == "paused"
```

暫停沒有「re-arm」的概念——客戶自己按「恢復跟單」（`POST /api/me/pause`
`{"action":"resume"}`）即可，旗標檔案權限正常的情況下 operator 不需要介入。

#### 第二級：平倉並撤銷（`POST /api/me/close-all`，簽章、一次性、不可逆）

請求檔：`$FILET_EXCHANGE_DIR/owner_close.json`（同帳號覆蓋，格式見
`src/spark/filet/close_all.py`）。與 `risk_unlock.json` 同一種一次性動作語意
（強制 600 秒時效），但**方向相反**：解鎖是拿掉一道保護，這個是主動要求引擎進入
受控收尾。

- 引擎每輪自己重新驗章（不信任 filet-api 已驗過，同換 leader／資金/風控設定的
  既有信任模型），通過 → 重用**既有**受控收尾路徑（`killswitch.trip`，
  `reason="owner_close"`）：撤全部掛單 → reduce-only 全平 → 覆寫 ARM 檔 → critical。
  **不是另一套平倉邏輯**——與 leader 被白名單撤銷（`reason="leader_revoked"`）走
  同一個 `killswitch.trip()`，兩者的差別只在 ARM payload 的 `reason`。
- **冪等靠 `is_tripped`**：一旦 ARM 檔寫下，同一份簽章（或任何後續 cycle）都不會
  再觸發第二次收尾，不需要另一層一次性消耗檔。
- `owner_close` **不進任何 rearm 清單**（`killswitch._AUTO_REARM_REASONS` 與
  `_MANUAL_REARM_REASONS` 皆不含它）——沒有冷靜期自動恢復、也沒有客戶自助解鎖的
  簽章路徑。這是刻意的：客戶已經明確選擇退出這顆引擎。

⭐ **result 標記檔**（2026-08-29 opus 審查 Critical 2/Suggestion 1 新增）：引擎每次
處理一筆平倉並撤銷請求（過期或成功收尾）都會在 engine→api 通道（`engine_health.py`
檔頭同一個拓撲，引擎可寫、filet-api 只讀）落一份
`$FILET_EXCHANGE_DIR/engine/close_all_result/<account_id>.json`，內容
`{"status": "expired"|"completed", "ts": ..., "request_issued_at": ...}`——
`/api/me/dashboard` 的 `status.close_request` 就是讀這份標記＋`owner_close.json`
的最新請求比對 `request_issued_at` 算出 `pending`/`expired`/`completed`。這份標記
**只在有新請求時被覆寫**，不會自己過期，所以「已處理過的殘留」與「客戶從未
重簽過」在檔案系統上分得清楚——這正是本節第 4 步要清乾淨它的原因。

#### owner 收尾後：引擎自行結束與自動重新啟用（2026-09-07 改版）

⭐ 平倉並撤銷完成後，引擎**不再永久停在 tripped 狀態等 operator 手動 re-arm**。
ARM payload 為 `reason=owner_close, phase=complete`（`killswitch.owner_close_terminal()`
判定）時，引擎發最後一則 critical（撤單張數、平倉張數；若有殘留暴險——`failures`／
`orders_not_cancelled` 非空——會在同一則訊息中明列，並註明「剩餘小額部位請用戶
自行至 Hyperliquid 收尾」，本站不代為處理）後，`main_loop` 正常返回（exit 0）。
unit 是 `Restart=on-failure`，不會被拉起，systemd 顯示 `inactive`，不再每 15
分鐘重複告警。

⭐ **重新跟單是全自動路徑，operator 不需要手動刪任何檔**：

1. 客戶在站上重新選定 leader 並簽章（`leaders_select`）。API 端偵測到該帳號的
   `close_all_result` 標記為 `completed` 即視同新客戶（`_close_all_completed`
   helper），照 READY 流程重驗授權與入金後補寫 pending。若客戶已在 Hyperliquid
   移除了 API wallet 導致 READY 不過，畫面會回到 onboarding 重新授權，
   `onboard_verify` 通過後同樣寫 pending，走同一條 watcher 路徑，不需要另外的
   人工分支。
2. auto-activate watcher 看到 pending 帳號已在 manifest、state 目錄有終態 ARM、
   且客戶已有新簽章 leader，便呼叫 `archive_owner_close()` 把 ARM、全期高水位、
   權益樣本一起搬進 `<state_root>/var/copytrade/owner_close_archive/<tripped_at>/`
   （歸檔，不是刪除——新一輪跟單＝新基準），接著呼叫
   `remove_close_all_requests()` 清掉 `owner_close.json` 裡該帳號的請求條目、
   `clear_close_all_result()` 清 result 標記檔，最後 `systemctl start` 重啟引擎。
3. 引擎本次啟動看到歸檔目錄非空，會發一則 warn 提示「先前曾平倉並撤銷 N 次，
   記錄已歸檔，本次為新一輪跟單」，避免客戶或 operator 誤以為是同一輪跟單延續。

⚠️ **唯一仍需人工介入的情況**：ARM phase 停在 `flatten_in_progress`（收尾中途
崩潰，不是終態，`owner_close_terminal()` 會回 None）——先人工檢查該帳戶實際
持倉／掛單狀態，確認安全後再刪 ARM 檔並重啟，同其餘 kill switch 路徑的既有
re-arm 慣例。

**排障**：

```bash
# 查某帳號的 owner_close 歷史（每個子目錄是一次 killswitch.tripped payload 的歸檔快照）
ls /opt/filet/state/<account_id>/var/copytrade/owner_close_archive/
```

對一個仍有終態 ARM（`reason=owner_close, phase=complete`）的帳號手動
`systemctl start filet-follower@<account_id>`（例如誤觸或排查用）是安全的：引擎
只會再跑一輪、再發一次終態通知後退出，不會誤開新倉——這是預期的 fail-closed
行為，不是 bug。

⚠️ **前端指引卡不代發鏈上撤銷**（plan 0.2 明文，v1 範圍）：客戶頁面在收尾完成
（`status.state == "halted"`）後只顯示「請至 Hyperliquid 官方介面移除 API wallet」
的說明卡＋外連 `https://app.hyperliquid.xyz/API`，不由本站自動送出撤銷交易——
operator 不需要（也不能）代勞這一步。

---

### 5.5.5 ⭐ 更新既有 follower 的 leader 登記值（`set_follower_leader.py`，2026-09-30）

**為什麼需要**：客戶簽章換 leader 後，名冊 `followers.json` **刻意**不被 API／引擎更新（`leader_change_apply.py` 檔頭的安全邊界），
引擎實際生效的 leader 只在引擎帳本＋心跳。自 c4632ac 起儀表板已改讀心跳，名冊過期只剩「排查誤導」與「狀態目錄整根重建時
引擎會回到登記值」兩個後果；要把登記值改對，只能用本 CLI（`filet_activate` 對已存在條目一律拒絕）。

```bash
cd /opt/filet/spark
ARGS="--account-id <id> --leader 0x... --manifest /opt/filet/spark/var/filet/followers.json \
      --leaders /opt/filet/spark/var/filet/leaders.json --user-leaders /var/lib/filet-exchange/user_leaders.json \
      --exchange-dir /var/lib/filet-exchange"
# 1) 以名冊目前的 owner 身分跑 dry-run（write_json_atomic 走 os.replace，執行者會變成新 owner）
sudo -u $(stat -c %U /opt/filet/spark/var/filet/followers.json) .venv/bin/python -m scripts.set_follower_leader $ARGS
# 2) 閘門：輸出必須同時有「引擎心跳：status=ok leader.address=<新 leader>」與「通過 is_still_permitted」，
#    否則不要加 --yes。心跳 leader 與新 leader 不同／為 None／stale／unreadable 時 --yes 會 exit 4——這是刻意的剎車：
#    寫進去會讓引擎判定 leader 變更並收斂部位（動真錢）；真的要換 leader 走客戶簽章流程，不是本 CLI。
sudo cp -a /opt/filet/spark/var/filet/followers.json /opt/filet/spark/var/filet/followers.json.bak-$(date +%Y%m%d)
sudo -u $(stat -c %U /opt/filet/spark/var/filet/followers.json) .venv/bin/python -m scripts.set_follower_leader $ARGS --yes
```

退出碼：0 成功或無變更；2 帳號不在名冊／參數或檔案讀取問題；3 白名單（精選 ∪ registry）不通過；4 引擎心跳核對不通過
（`--allow-engine-mismatch` 可略過，只在你完全清楚後果時用）。不重啟引擎、不動 `leader_changes.json`／pending。

### 5.6 activate 一個 follower（人工 CLI）

⚠️ **必須指定絕對路徑或先 `cd`**：`--pending`／`--manifest` 的預設值是 CWD 相對的，
在錯的目錄跑會寫出一份引擎讀不到的 manifest（引擎讀的是
`/opt/filet/spark/var/filet/followers.json`），症狀是「activate 說成功了，
follower 起來卻找不到自己」。

⭐ `--leaders` **沒有預設值**（2026-07-20）：不給它、且 env 也沒有 `FILET_LEADERS_PATH`
→ CLI 直接 exit 2（與缺 `FILET_BUILDER_ADDR` 同一處理）。這是刻意的——本 CLI 由人工在
某台機器的某個目錄執行，「用哪一份白名單把關」不該由一個看不見的預設值決定。下面的
指令已經明給了它，照抄即可；`--leaders` 給了就以它為準（管理端當下的明確指示優先於 env）。

```bash
cd /opt/filet/spark
sudo FILET_BUILDER_ADDR=<builder 位址> \
  ./.venv/bin/python -m scripts.filet_activate <account_id> \
  --pending  /var/lib/filet-api/pending.json \
  --manifest /opt/filet/spark/var/filet/followers.json \
  --leaders  /opt/filet/spark/var/filet/leaders.json \
  --leader   <leader 位址>

# 驗收：manifest 裡有這筆、leader 是預期的那個
sudo python3 -m json.tool /opt/filet/spark/var/filet/followers.json | grep -A5 <account_id>

sudo mkdir -p /opt/filet/state/<account_id>
sudo chown filet-engine:filet-engine /opt/filet/state/<account_id>
sudo chmod 700 /opt/filet/state/<account_id>
sudo systemctl start filet-follower@<account_id>
```

#### ⭐⭐ 健康面板的資料來自**引擎發布的心跳**，狀態根維持 `0700`（不要放寬）

`0700` 表示只有 `filet-engine` 讀得到狀態根，而營運健康面板跑在 **filet-api** 進程裡
——直讀一律讀不到。**這個權限維持不變，不要改成 0750。**

> ⚠️ 本節在 2026-07-19 之前建議 `chmod 0750 /opt/filet/state/<account_id>` 來讓面板
> 看得到資料。**那個建議已被撤回，不要照做。** 理由：面板需要的是幾個摘要值
> （kill switch 有沒有跳、樣本夠不夠、跟誰、押多大），而狀態根裡裝的是引擎的**全部**
> 狀態——equity 樣本序列、kill switch ARM 檔、兩份已兌現 nonce 帳本、告警流水。
> 為了讀五個數字而把這一整包交給另一個進程，是拿「廣泛的讀取權」換「窄的資訊需求」。

**取而代之**：引擎每個 cycle 主動往 §5.5.1 的 **engine→api 子通道**發布一份窄的健康
摘要（`/var/lib/filet-exchange/engine/health/<account_id>.json`），面板從那裡讀。
設計與換 leader 同構——**發布一份窄的產物，優於開放廣泛的讀取權**——只是通道反向。
實作與威脅模型見 `src/spark/filet/engine_health.py` 檔頭。

心跳只含摘要，**結構性地不含**簽章／nonce／密鑰材料：寫入邊界會掃描整份 payload，
命中就拒寫（`tests/test_engine_health.py` 釘住）。

- **面板每列的 `basis`** 說明那一列的 kill switch 與覆蓋度出自直讀（`state_root`，
  只有在有人放寬過權限時才會出現）還是心跳（`heartbeat`）。
- **`heartbeat_status` 三態不折疊**，處置各不相同：
  | 值 | 意思 | 先做什麼 |
  |---|---|---|
  | `ok` | 心跳新鮮（≤ 600s） | 無 |
  | `missing` | 從未寫過 | 檢查 §5.5.1 的 `engine/` 子目錄建了沒、權限對不對 |
  | `stale` | 有心跳但過期 | `systemctl status filet-follower@<account_id>`；引擎在跑卻過期＝寫不進子通道 |
  | `unreadable` | 檔案在但讀不出來／格式壞 | 看檔案本身 |
- ⭐ **過期的心跳不會被當成目前狀態顯示**：`stale` 時面板只多出「最後心跳時刻」與
  「心跳年齡」兩格，心跳裡的值一個都不會被填進現況欄位
  （回歸測試：`tests/test_api_ops.py::test_stale_heartbeat_is_never_shown_as_current_state`）。
  一份 40 分鐘前的「kill switch 未觸發」在客戶的引擎已經熔斷的當下顯示成現況，
  是本面板最不能犯的錯。

> ⭐ 面板**不會**因為讀不到就顯示「未觸發／健康」。這一格曾經是個真的 bug：
> Python 的 `Path.exists()` 會把 PermissionError 吞成 `False`，於是一個**確實已經
> 熔斷**的 follower 會被回報成「kill switch 未觸發」。現在由
> `ops.state_root_status()` 先探測可讀性，讀不到一律整列標未知
> （回歸測試：`tests/test_api_ops.py::test_unreadable_state_root_never_reports_killswitch_as_untripped`）。

```bash
# 驗收：activate 並啟動 follower 之後，等一個 cycle（預設 60s），心跳應該落地
sudo -u filet-api test -r /var/lib/filet-exchange/engine/health/<account_id>.json \
  && echo "心跳 OK（面板會有資料）" || echo "★ 心跳缺席：見 §5.5.1 的子目錄與權限"

# 狀態根**維持** 0700：這一條應該印「api 不可讀 OK」
sudo -u filet-api test -r /opt/filet/state/<account_id> \
  && echo "★ 注意：狀態根已被放寬，面板會改用直讀（basis=state_root）" \
  || echo "api 不可讀 OK（面板改用心跳，這是預期的部署形態）"
```

---


### ⚠️ 5.7a 改動 `leader_perf` 投影欄位後：必須手動重跑一次快照

<!-- 2026-07-19 實機部署發現 -->
`_leader_perf_public` 刻意用 `if k in row`（不是 `.get()`）投影——**後端刻意不給的鍵不得被憑空造出來**。
代價是：**磁碟上的快照若由舊碼產生，就沒有新欄位**，而部署本身不會重生快照。

**實際發生過的失效**：改版目的是「績效數字必須帶資料不足警示」，但部署後 API 照樣吐出年化數字、
**一個警示都沒有**——因為快照是舊碼的。若沒發現，這個狀態會持續到隔天 00:10 UTC timer 觸發。
**失效方向剛好是這次改版要根除的那一個。**

```bash
sudo systemctl start filet-leaderboard.service
# 驗收：確認新欄位真的在快照裡（改成你這次新增的欄位名）
sudo -u filet-api /opt/filet/spark/.venv/bin/python - <<'EOF'
import json, glob
f = sorted(glob.glob("/var/lib/filet-api/leaderboard/watchlist/*.json"))[-1]
w = json.load(open(f))["rows"][0]["perf"]["windows"]["perpMonth"]
print([k for k in sorted(w) if "insufficient" in k or "extrapolated" in k])
EOF
```

**通則**：任何改動「資料生產者 → 投影 → API」這條鏈的欄位契約時，部署完都要問一句
**「磁碟上的資料是舊碼產生的嗎？」**——程式碼對、部署對、資料舊，是這條鏈特有的失效。

### 5.6a ⭐⭐ 自動啟用 watcher（取代人工 activate；2026-07-30 使用者裁決）

產品僅內部使用期間，§5.6 的人工核可由 `filet-auto-activate.timer` 自動化：
用戶完成綁定＋入金（pending 有條目）**且**已在跟單頁簽章選定 leader → watcher
自動建 env／state、寫 manifest、`systemctl start`。**三道把關取代人眼**：
(1) 結構性核對（builder pin／account_id 衍生綁定／network 合法）先於一切；
(2) 用戶簽章重驗（`verify_leader_change`）——API 被打穿也偽造不了用戶私鑰簽的選擇；
(3) 白名單 ∪ user registry 准入（`is_selectable`，**選擇時**述詞；引擎持續驗證用的
是較寬的 `is_still_permitted`——兩者不同是刻意的，見 leaders.py 檔頭）。
watcher 以私有狀態檔區分「自己啟動的」與「人工啟動／人工停機的」：
`systemctl stop` 停掉的引擎**不會**被 watcher 復活（用戶重按「完成綁定」只會清佇列＋告警）。
CLAUDE.md 紅線 5 的例外條款即本路徑（`COPY_LIVE_TRADING=true` 範本）；
**對外開放前必須回頭重審**：`systemctl disable --now filet-auto-activate.timer`
即回到 §5.6 人工流程，程式碼零改動。

```bash
# 1) env 範本（watcher 對 REPLACE_WITH 殘留 fail-closed，填好才會啟用任何人）
sudo cp deploy/follower.env.autoactivate.example /etc/filet/follower.env.template
sudo chmod 600 /etc/filet/follower.env.template
sudo vim /etc/filet/follower.env.template   # 填 TG token / chat id

# 2) 安裝 unit（先填 service 檔裡的 REPLACE_WITH_BUILDER_ADDRESS）
sudo cp deploy/filet-auto-activate.{service,timer} /etc/systemd/system/
sudo vim /etc/systemd/system/filet-auto-activate.service
sudo systemctl daemon-reload
sudo systemctl enable --now filet-auto-activate.timer

# 3) 驗收：手動跑一輪；有 pending 但沒人選 leader 時應為 0 且無動作
sudo systemctl start filet-auto-activate.service
journalctl -u filet-auto-activate.service -n 20
```

排錯：`journalctl -u filet-auto-activate` 的 `CRITICAL 啟用失敗 account=...` 逐條目
隔離——單一壞條目不擋其他人，條目保留在 pending 供調查，下輪自動重試。

#### ⚠️⚠️ 5.6a-1 升級既有機器：範本必須先刪掉風控四鍵（2026-07-30，錢包主人自選風控）

風控相關鍵自本次改動起**由 watcher 逐用戶代入**（它們是客戶在跟單頁自己選的，
不再是全體共用的範本值），因此與 `SPARK_*` 同列 `GENERATED_KEYS`：

```
COPY_RISK_CONTROLS_ENABLED   COPY_MAX_DRAWDOWN_PCT       COPY_SIZE_TOLERANCE
COPY_MAX_TOTAL_DRAWDOWN_PCT  COPY_FLATTEN_ON_BREACH      COPY_RISK_COOLDOWN_HOURS
```

**現行正式機的 `/etc/filet/follower.env.template` 有 `COPY_MAX_DRAWDOWN_PCT` 與
`COPY_SIZE_TOLERANCE` 兩行**，新程式碼會因此在每一輪的範本 pre-flight 直接 `SystemExit`
——**沒有人會被啟用**（fail-closed，不是壞掉：舊範本＋新程式會讓「客戶選的」與
「範本寫的」重複定義同一個鍵，而哪個生效取決於 EnvironmentFile 的載入細節）。
所以推碼與改範本必須在**同一次**部署完成：

```bash
# 1) 刪掉範本裡的兩行（其餘內容如 TG token、COPY_CAPITAL_UTILIZATION 不動）
sudo cp -a /etc/filet/follower.env.template \
           /etc/filet/follower.env.template.bak-$(date -u +%Y%m%dT%H%M%SZ)
sudo sed -i -E '/^(COPY_MAX_DRAWDOWN_PCT|COPY_SIZE_TOLERANCE)=/d' \
  /etc/filet/follower.env.template

# 2) 驗收：六個鍵在範本裡都必須是 0 個命中（只印計數，不印值）
sudo grep -cE '^(COPY_RISK_CONTROLS_ENABLED|COPY_MAX_DRAWDOWN_PCT|COPY_MAX_TOTAL_DRAWDOWN_PCT|COPY_FLATTEN_ON_BREACH|COPY_SIZE_TOLERANCE|COPY_RISK_COOLDOWN_HOURS)=' \
  /etc/filet/follower.env.template   # 預期：0

# 3) 驗收：手動跑一輪，pre-flight 必須通過（沒有 SystemExit）
sudo systemctl start filet-auto-activate.service
journalctl -u filet-auto-activate.service -n 20 --no-pager
```

**既有正在跑的 follower 不受影響、也不要去動**：他們的 env 已經有自己的
`COPY_MAX_DRAWDOWN_PCT`，`COPY_RISK_CONTROLS_ENABLED` 缺席時引擎預設 `True`
（＝維持現有風控，安全側）。

⭐ **既有客戶要改風控，不再需要人工編 env**（2026-07-30 起）：客戶在跟單頁自己簽章
提交，引擎每輪讀取並套用（`src/spark/filet/risk_settings_apply.py`）。簽章記錄落在
交換目錄的 api→engine 通道（與 `capital_settings.json` 同一格、同樣 0644），
**不需要任何新的部署步驟**——該目錄在 §5.5.1 已建立。人工編 env 仍然有效，
但那是後備手段，不是常規路徑。

⭐ **熔斷後的恢復**：客戶可在頁面上按「立即恢復跟單」（簽章 → 引擎下一輪解除鎖定），
或等冷靜期（`COPY_RISK_COOLDOWN_HOURS`，預設 12 小時）屆滿自動恢復。
⚠️ 兩條路都**不適用**於 `reason=leader_revoked` 的鎖定——那是治理動作，
只能由營運端處理（`killswitch.rearm_allowed_for` 結構性保證）。

### 5.7 ⭐ 兩個定時任務（leaderboard 快照 ＋ 績效序列取樣）

> 編號 `5.7` 是**附加**在 §5 尾端的新章節（不重編任何既有編號，程式碼與文件裡對
> §5.5.1／§5.6 的引用不受影響——沿 §5.5.1 的同一個插入慣例）。

兩個 timer 都跑在 `filet-api` 帳號下、都只讀上游、都把結果寫進 `/var/lib/filet-api`。
兩者的抓取對象都來自**同一個 leader 白名單**（§5.5 的 `leaders.json`），所以白名單
新增 leader 之後不需要再同步任何 env。

| Timer | 節奏 | 產物 | 漏跑的後果 |
|---|---|---|---|
| `filet-leaderboard` | 每日 00:10 UTC | 全站 top-N ＋ watchlist 快照 | **可補**：明天再抓一次最新值即可 |
| `filet-perf-series` | 每 12 小時（00:05／12:05 UTC） | leader 績效時間序列 | ⭐⭐ **不可補**：見下方警告 |

#### ⚠️⚠️ `filet-perf-series` 是 append-only 且**無法回填**——它的存活監控比其他 timer 重要

這支腳本抓的是 Hyperliquid 的 `perpDay` 窗，**該窗只保留 24 小時**。漏跑一次就是
**那個 12 小時窗的資料點永久消失**，明天、下週、任何時候都補不回來——上游根本
不再持有那段資料。

而且後果不只是「少一個點」：序列的拼接靠**相鄰兩次取樣的重疊**把窗內累積 PnL 重定
基準（12 小時抓一次 → 約 12 小時重疊）。漏一次 ⇒ 重疊消失 ⇒ 拼接時**產生一個新的
分段**，那個斷點會一路留在往後所有的績效圖上。

所以：

- unit 檔**刻意沒有** `ExecStart` 的 `-` 前綴（與 `filet-leaderboard` 的全站快照那條
  相反）——失敗必須讓 unit 進 `failed`，被監控看見。
- **這一支的失敗必須有人處理**，不能像日常告警那樣攢著。它與其他 timer 不同的地方
  在於「晚點再看」這個選項不存在：等你看到的時候，資料已經沒了。
- `Persistent=true` 只救「關機期間錯過、開機後仍在同一個 bucket 內」的情形。補跑若
  已跨進下一個 bucket，漏掉的那個窗**永久缺席**（會顯示為新分段，是可見的證據而不是
  靜默的洞）。

#### 安裝與啟用

```bash
sudo cp /opt/filet/spark/deploy/filet-leaderboard.service /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-leaderboard.timer   /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-perf-series.service /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-perf-series.timer   /etc/systemd/system/
sudo systemctl daemon-reload

# ⚠️ enable --now 的是 **.timer**，不是 .service。
# enable 錯對象（enable 了 .service）會讓這支 oneshot 在**每次開機**跑一次、
# 而且從此不再定時跑——症狀是「資料每隔幾天才有一筆」，很久沒有人會發現。
sudo systemctl enable --now filet-leaderboard.timer
sudo systemctl enable --now filet-perf-series.timer
```

#### 驗收（四條都要跑）

```bash
# 驗收 1：兩個 timer 都已排程，且下次觸發時間合理（00:10／00:05 或 12:05 UTC）
systemctl list-timers 'filet-*' --all --no-pager
# 預期：兩行都在，NEXT 欄有時間、不是 n/a（n/a = timer 沒 enable 或 OnCalendar 寫錯）

# 驗收 2：手動各跑一次，確認**現在就能成功**（不要等到明天才發現 env 或權限錯）
sudo systemctl start filet-leaderboard.service
systemctl status filet-leaderboard.service --no-pager -l   # 預期：SUCCESS（oneshot 跑完即 inactive）
sudo systemctl start filet-perf-series.service
systemctl status filet-perf-series.service --no-pager -l   # 預期：SUCCESS

# 驗收 3：產物真的落地了（unit 回 SUCCESS 但沒有檔＝白名單是空的／路徑錯）
# 版面出自 scripts/watchlist_snapshot.py 與 filet/perf_series.py 的 series_dir_for：
#   <FILET_DATA_DIR>/leaderboard/watchlist/<YYYY-MM-DD>.json    （一天一個檔）
#   <FILET_DATA_DIR>/leaderboard/perf_series/<address>.jsonl    （一個 leader 一個檔）
# ⚠️ 副檔名是 .jsonl 不是 .json（2026-07-19 實機重新部署發現，原文件寫錯）——
# 實際出自 `series_path_for`（src/spark/filet/perf_series.py:105，append-only 每行一筆）。
# 照舊文找 .json 會一個檔都找不到，誤判成「產物沒落地」而去查根本沒壞的 timer。
sudo ls -l /var/lib/filet-api/leaderboard/watchlist/   | tail -5
sudo ls -l /var/lib/filet-api/leaderboard/perf_series/ | tail -5
# 預期：watchlist 有今天日期的檔；perf_series 每個白名單 leader 各一個檔，
# 且 mtime 是剛才那次手動執行。⭐ 沒有檔就是**現在**要查，不是明天
# （perf_series 尤其：等到明天，今天漏掉的那兩個窗已經永遠補不回來了）

> ⚠️ **同一個 12h 窗內重跑會被冪等跳過**（`appended=0 idempotent_skips=1`），這是**正確行為**不是故障。
> 此時 mtime 仍是上一次取樣的時間——不要據此判定「產物沒落地」。<!-- 2026-07-19 實機發現：文件原文會把正確行為誤判成失敗 -->

# 驗收 4：⭐⭐ **四個** unit 看到的是同一份白名單（抓取對象與「誰能被選」的單一來源）
# --value 不可省略（同 §5.5.2 驗收 2 的方框）：這裡是逐字元比對四行輸出。
#
# ⚠️ 2026-07-20 之前這條只比對兩個 timer，而**在 filet-api 這端根本不成立**：
# 那時 `filet-api.service` 沒有宣告 FILET_LEADERS_PATH（宣告數 0），API 走的是程式
# 的隱含預設，只因為它的 WorkingDirectory 恰好是 repo 根、預設值又錨定 repo 根，
# 兩邊才「恰好」是同一個檔。也就是說：**當時最需要被驗的那一格，驗收指令量不到。**
# 現在四個 unit 全部顯式宣告（漏設即拒絕啟動），這條才真的證明了單一來源。
for U in filet-api filet-follower@probe filet-leaderboard filet-perf-series; do
  printf '%-24s ' "$U"
  systemctl show "${U}.service" -p Environment --value | tr ' ' '\n' \
    | sed -n 's/^FILET_LEADERS_PATH=//p'
done
# 預期：四行的值逐字元相同，且等於 §5.5 建立的 leaders.json 路徑。
# ⭐ 任何一行是**空的**就是本節最重要的失敗：那個 unit 沒宣告 → 該服務會拒絕啟動
#   （filet-api／follower）或該次取樣會 failed（兩個 timer）。
#
# `filet-follower@probe` 的 `probe` 是**合成實例名**（同 §5.5.2 驗收 2 的說明）：
# systemd 對任意實例名都會展開 `%i`，unit 不必啟動、帳號不必存在。模板 unit 本身
# （`filet-follower@.service`，沒有實例名）則問不出展開後的值，所以這裡一定要帶一個名字。

# 一行式的自動判定（不想用眼睛比四行時用這個）
UNIQ=$(for U in filet-api filet-follower@probe filet-leaderboard filet-perf-series; do
         systemctl show "${U}.service" -p Environment --value | tr ' ' '\n' \
           | sed -n 's/^FILET_LEADERS_PATH=//p'; done | sort -u | wc -l)
[ "$UNIQ" = "1" ] && echo "四個 unit 同一份白名單 OK" \
  || echo "★ 失敗：四個 unit 的白名單不一致或有人沒宣告（不同值個數=$UNIQ）"
```

#### 例行監控（`filet-perf-series` 需要比其他 timer 更積極的檢查）

```bash
# 有沒有跑失敗（⭐ perf-series 出現在這裡就是資料已經開始缺了）
systemctl list-units 'filet-*' --state=failed --no-pager

# 最近幾次執行的結果
sudo journalctl -u filet-perf-series --since '3 days ago' --no-pager | tail -30

# ⭐ 最直接的檢查：序列檔最後更新是多久以前？超過 ~12.5 小時就代表漏了一個窗
sudo ls -lt --time-style=long-iso /var/lib/filet-api/leaderboard/perf_series/ | head -5
```

> 營運後台的健康面板（`/api/ops/health`）看的是 **follower 引擎**的存活，**不涵蓋
> 這兩個 timer**。timer 的存活由 `systemctl list-timers` 與上面的 `--state=failed`
> 檢查負責——兩者是不同的東西，不要以為面板是綠的就代表序列還在收。

---

### 5.8 ⭐ 每日跨 follower 日報（`filet-daily-report`，含營收關鍵告警推播）

> 編號 `5.8` **附加**在 §5 尾端（不重編既有編號，沿 §5.5.1／§5.7 的插入慣例）。

跨 follower 日報跑在 `filet-engine` 帳號下（**不是** `filet-api`：它要讀 per-follower
狀態根 `/opt/filet/state/<id>` 做換 leader 對帳，那一層是 `filet-engine:filet-engine 0700`，
只有引擎帳號讀得到）。它每日算一次北極星（builder fee 增量），並輸出兩類**營收關鍵**
告警——都會同時進報表檔／`journalctl`，**並推到 Telegram**：

| 告警 | 觸發 | 不推播的後果 |
|---|---|---|
| **builder 資格異常** | builder 的 perp 淨值跌破 100 USDC，或 account abstraction mode 非 standard | builder fee **無聲**停止累積：成交照常、log 正常，只有收入曲線悄悄變平 |
| **換 leader 未生效** | 客戶簽了、API 收了，引擎卻從沒套用（逾時未兌現） | 客戶以為換好了，實際仍跟舊 leader；三種成因（路徑不通／權限錯／引擎沒跑）症狀相同、兩邊 log 都正常 |

> ⭐⭐ 這兩類失效的共同點是「一切看起來正常但錢已經受影響」。推播是唯一能在**當下**
> 觸達的通道（報表檔與 journal 埋著，沒人會即時去翻）。**部署後務必實測 Telegram 收得到**
> （下方驗收 3），否則等於沒接。

#### 前置 1：Telegram 憑證檔 `/etc/filet/telegram.env`（**絕不進 repo**）

憑證只放伺服器這個檔，unit 用 `EnvironmentFile=-/etc/filet/telegram.env` 注入
（`-` 前綴＝檔案不存在也不擋啟動，此時日報降級成不推播、其餘照跑）。**格式如下，值請填
自己的 bot token 與 chat id——不要把真值寫進任何 repo 檔案或 commit**：

```bash
# 內容格式（token/chat 為佔位，換成真值）：
#   COPY_TG_BOT_TOKEN=123456:REPLACE_WITH_BOT_TOKEN
#   COPY_TG_CHAT_ID=REPLACE_WITH_CHAT_ID
# （選配）COPY_TG_MUTED=  # critical 永不受靜音影響，日報告警一律送達
sudo install -m 640 -o root -g filet-engine /dev/null /etc/filet/telegram.env
sudo -e /etc/filet/telegram.env    # 用編輯器填入上面兩行的真值

# 權限驗證：root:filet-engine 0640——filet-engine 讀得到、其他帳號讀不到
sudo ls -l /etc/filet/telegram.env
# 預期：-rw-r----- 1 root filet-engine ... /etc/filet/telegram.env
```

#### 前置 2：報表與快照的落點（`filet-engine` 可寫，`var/filet` 本身維持 root:root）

日報唯二要**寫**的是報表目錄與 builder accrued 快照。它們在 `/opt/filet/spark/var/filet`
底下，而該目錄刻意是 `root:root 755`（承載 `leaders.json` 承重點，見 §2）——所以只把這
**兩個子項**建立成 `filet-engine` 擁有，並在 unit 的 `ReadWritePaths` 精準授權這兩個，
`var/filet` 目錄本身不放寬（`leaders.json` 644 root:root 仍寫不到）：

```bash
sudo mkdir -p /opt/filet/spark/var/filet/reports
sudo chown filet-engine:filet-engine /opt/filet/spark/var/filet/reports
sudo chmod 700 /opt/filet/spark/var/filet/reports

# 快照檔預先建成合法 JSON（空 builders）並 chown——ReadWritePaths 指向檔案，
# 檔案必須在 unit 啟動前存在。內容 {"builders": {}} 語意上等同「無檔＝0」，首跑安全。
echo '{"builders": {}}' | sudo tee /opt/filet/spark/var/filet/builder_accrued_snapshot.json >/dev/null
sudo chown filet-engine:filet-engine /opt/filet/spark/var/filet/builder_accrued_snapshot.json
sudo chmod 600 /opt/filet/spark/var/filet/builder_accrued_snapshot.json
```

#### 安裝與啟用

```bash
sudo cp /opt/filet/spark/deploy/filet-daily-report.service /etc/systemd/system/
sudo cp /opt/filet/spark/deploy/filet-daily-report.timer   /etc/systemd/system/
sudo systemctl daemon-reload

# ⚠️ enable --now 的是 **.timer**，不是 .service（enable 錯對象會讓 oneshot 每次
# 開機跑一次、從此不再定時——症狀是「報表每隔幾天才有一筆」，很久沒人會發現）。
sudo systemctl enable --now filet-daily-report.timer
```

#### 驗收（三條都要跑）

```bash
# 驗收 1：timer 已排程，NEXT 欄有時間（不是 n/a）
systemctl list-timers 'filet-daily-report*' --all --no-pager
# 預期：一行，NEXT 落在明天 00:20 UTC 附近（+ 最多 5 分隨機延遲）

# 驗收 2：手動跑一次確認**現在就能成功**（不要等明天才發現 env 或權限錯）
sudo systemctl start filet-daily-report.service
systemctl status filet-daily-report.service --no-pager -l   # 預期：SUCCESS（oneshot 跑完 inactive）
# 產物落地：今天日期的報表檔（版面出自 scripts/filet_daily_report）
sudo ls -l /opt/filet/spark/var/filet/reports/ | tail -3
# 預期：有 <YYYY-MM-DD>.md，mtime 是剛才這次執行

# 驗收 3：⭐⭐ **Telegram 真的收得到**（營收關鍵——沒實測過等於沒接）
# 最可靠的實測：暫時把某個 mainnet builder 的門檻查詢引導到不合規，或直接送一則測試：
sudo -u filet-engine bash -c 'set -a; . /etc/filet/telegram.env; set +a; \
  /opt/filet/spark/.venv/bin/python -c "
from spark.copytrade.notifier import TelegramNotifier
n = TelegramNotifier.from_env()
print(\"sent:\", n.critical(\"builder合規\", \"[部署驗收] filet-daily-report 推播測試，收到請忽略\", dedup_key=\"deploy_probe\"))
"'
# 預期：印出 sent: True，且該 Telegram 頻道收到一則 [CRIT] builder合規 | ... 訊息。
# sent: False → 憑證錯／頻道錯，回頭查前置 1（此時日報會靜默不推，最危險的失效方向）。
```

#### 監控

```bash
# 有沒有跑失敗（⭐ unit 刻意無 `-` 前綴：失敗會進 failed，這裡就看得到）
systemctl list-units 'filet-daily-report*' --state=failed --no-pager
# 最近幾次執行
sudo journalctl -u filet-daily-report --since '3 days ago' --no-pager | tail -30
```

### 5.8a ⭐⭐⭐ 部署 I-27 修復：accrued 歷史序列改走 `FILET_ACCRUED_HISTORY_PATH`（2026-09-02）

<!-- 2026-09-02: I-27 事故修復——舊版硬編相對路徑 var/copytrade/accrued_history.jsonl，
不在 filet-daily-report.service 任何 ReadWritePaths 底下，ProtectSystem=strict 下
每日 `OSError: Read-only file system`，北極星／builder 合規／換 leader 對帳／營收告警
兩天沒跑。修法：路徑改由 env `FILET_ACCRUED_HISTORY_PATH` 決定（daily-report 與 api
兩個 unit 逐字元同值），落在既有 `ReadWritePaths=/opt/filet/spark/var/filet/reports`
底下，不必新增放行。-->

`scripts/copytrade_daily_report.append_accrued_history` 與
`src/spark/publicapi/config.py` 的 `Config.accrued_history_path` 現在讀**同一個**
env 名。部署本次修復（含 rsync 新版 `deploy/*.service`）之後，需要**一次性**把播種檔
從舊路徑搬到新路徑，再重啟兩個 unit：

```bash
# 0) ⭐ reports 目錄的 owner/group/mode 必須是 filet-engine:filet-api 2750（setgid）：
#    日報（filet-engine）寫、API（filet-api）讀。2026-07-28～09-02 日報連續 36 天失敗，
#    三種錯誤（builder_accrued_snapshot.json 權限 → reports/ 是 root:root 700 →
#    history 路徑不在 ReadWritePaths）全是這個目錄樹的 owner 沒照 unit 的 User= 設。
#    setgid 讓日報用 os.replace 產生的新檔自動繼承 filet-api 群組（644 可讀）；
#    少了 setgid，日報下次寫出的檔會變 filet-engine:filet-engine，API 讀不到 →
#    /api/public/stats 的 routed_volume 靜默變 null（2026-09-02 實際發生）。
sudo chown -R filet-engine:filet-api /opt/filet/spark/var/filet/reports
sudo chmod 2750 /opt/filet/spark/var/filet/reports
sudo chmod 644 /opt/filet/spark/var/filet/reports/*.md 2>/dev/null || true

# 1) 播種檔搬家（若舊檔存在；沒有就跳過，新路徑首跑會自己生成空歷史）
if [ -f /opt/filet/spark/var/copytrade/accrued_history.jsonl ]; then
  sudo install -o filet-engine -g filet-api -m 644 \
       /opt/filet/spark/var/copytrade/accrued_history.jsonl \
       /opt/filet/spark/var/filet/reports/accrued_history.jsonl
fi

# 2) unit：daily-report 直接用 rsync 帶來的新版；filet-api 正式機的主檔含機密 Environment
#    行（§5.1a），**不要整檔覆蓋**，改 drop-in（與既有 leaders-path.conf 同法）：
sudo mkdir -p /etc/systemd/system/filet-api.service.d
printf '[Service]\nEnvironment=FILET_ACCRUED_HISTORY_PATH=/opt/filet/spark/var/filet/reports/accrued_history.jsonl\n' \
  | sudo tee /etc/systemd/system/filet-api.service.d/accrued-history.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart filet-api.service
sudo systemctl start filet-daily-report.service

# 3) 驗收：journalctl 無 Traceback，且新路徑檔案確實被寫入
sudo journalctl -u filet-daily-report --since '5 min ago' --no-pager | tail -30
sudo ls -l /opt/filet/spark/var/filet/reports/accrued_history.jsonl
# 預期：mtime 是剛才這次執行；systemctl status filet-daily-report --no-pager -l 顯示
# SUCCESS（不是上次跑留下的 failed）。

# 4) 驗收：兩個 unit 的**有效**值逐字元相同（本地離線斷言見 tests/test_deploy_artifacts.py）。
#    ⚠️ 用 systemctl show 看有效環境，不要 grep 主檔——正式機的 FILET_LEADERS_PATH 與
#    FILET_ACCRUED_HISTORY_PATH 都在 drop-in，grep 主檔會誤判「缺少」。
for u in filet-daily-report filet-api; do
  systemctl show $u -p Environment | tr ' ' '\n' | grep FILET_ACCRUED_HISTORY_PATH
done
# 5) 驗收：API 身分讀得到（讀不到＝首頁路由量靜默 null）
sudo -u filet-api test -r /opt/filet/spark/var/filet/reports/accrued_history.jsonl && echo READABLE
curl -s https://trade.filet.app/api/public/stats   # routed_volume_usd_total 不得為 null
```

---

### 5.8b 聯絡表單 SMTP（`/contact`，2026-09-02，選配）

<!-- 2026-09-02: /contact 聯絡頁上線。Gmail SMTP_SSL 寄信通道，USER/PASS 成對，
都不設時端點回 503（表單頁仍可開，顯示 mailto 保底）。見
docs/superpowers/plans/2026-09-02-contact-page.md Task 4。
2026-09-02 追加（reviewer Critical）：落地方式改用 EnvironmentFile（同 §5.8「Telegram
憑證檔」款式）——**不要**用 `systemctl edit` drop-in 行內 `Environment=` 放密碼，那條路落
地會是 0644，`systemctl cat` 對所有登入本機的帳號可讀。 -->

1. 申請：Google 帳號 → 安全性 → 兩步驟驗證開啟 → 「應用程式密碼」→ 建一組（16 碼），只出現一次。
2. 落地：憑證只放伺服器 `/etc/filet/contact.env`（**絕不進 repo**），unit 用
   `EnvironmentFile=-/etc/filet/contact.env` 注入（`-` 前綴＝檔案不存在也不擋啟動，此時
   端點回 503，見下方驗收 5）。**不要**用 `sudo systemctl edit filet-api` 的行內
   `Environment=` 放密碼——那條 drop-in 檔落地權限是 0644，`systemctl cat filet-api` 對
   所有登入本機的帳號可讀，等於把 Gmail 應用程式密碼公開給整台機器的使用者。
   ⭐ 正式機實況（2026-09-02 13:50 UTC 落地）：`EnvironmentFile=` 那一行**不是**靠重裝 unit 主檔，
   而是 drop-in `/etc/systemd/system/filet-api.service.d/contact-env.conf`（內容只有 `[Service]` ＋
   `EnvironmentFile=-/etc/filet/contact.env`，不含任何密碼）——與 leaders-path／accrued-history／
   explore-cache 三個既有 drop-in 同款，避免覆蓋主檔上手動加的 TG 兩行（§5.1a）。
   查有效值：`systemctl show filet-api -p EnvironmentFiles`。

```bash
# 內容格式（密碼為佔位，換成 Google 應用程式密碼；不要把真值寫進任何 repo 檔案或 commit）：
#   FILET_CONTACT_SMTP_USER=goldwisetw@gmail.com
#   FILET_CONTACT_SMTP_PASS=REPLACE_WITH_GMAIL_APP_PASSWORD
#   FILET_CONTACT_TO=goldwisetw@gmail.com
sudo install -m 640 -o root -g filet-api /dev/null /etc/filet/contact.env
sudo $EDITOR /etc/filet/contact.env      # 貼上面三行
sudo systemctl daemon-reload && sudo systemctl restart filet-api
# 驗收：systemctl show filet-api -p EnvironmentFiles 含 /etc/filet/contact.env；
#       ls -l /etc/filet/contact.env → -rw-r----- root filet-api
```

3. 驗收：

```bash
curl -s -X POST https://trade.filet.app/api/public/contact \
  -H 'Content-Type: application/json' \
  -d '{"name":"runbook-check","email":"goldwisetw@gmail.com","message":"deploy verification message"}'
# 期望 {"ok":true}，且 goldwisetw@gmail.com 收件匣出現「[Filet 聯絡表單] runbook-check」
# （Gmail 自己寄給自己有時歸入「寄件備份」或被合併為同一串；搜尋主旨確認）
```

4. 限流：同一 IP 10 分鐘 3 次，超過 429；驗收後不要連打。
5. 未設定時的症狀：送出回 503「聯絡表單暫時無法使用」，頁面照常顯示 mailto 保底。

---

### 5.8c ⭐⭐ 重啟前預熱探索索引快照（`EXPLORE_INDEX_VERSION` 升版必做；2026-09-05 使用者裁決：**以後一律照此**）

<!-- 2026-09-05: 探索指標統一部署（a1b0a88）首次採用。版本升級會讓 filet-api 忽略舊快照、
冷建 300 個地址（每地址 4–5 個 HL 呼叫 × 0.7s 節流 ＋ 429 退避）約 12–20 分鐘，期間
/explore 顯示「建置中」空榜。本節把冷建搬到本機做，正式機重啟即有完整榜單。 -->

> ⚠️ **2026-09-30 補註（§5.8e 之後本節的前提已變）**：探索資料現在持久化在 `explore.db`，publisher 重啟後第一次
> 有變更就從**本機 DB** 合成新版快照，不打 HL——c4632ac（v4→v5）實測 `initializing` **139 秒**後恢復 300 列。
> 也就是說「版本升級＝冷建 12–20 分鐘」這個前提不再成立，本節的本機預熱可以省略；若仍要預熱，下方的本機
> `run_api` 指令**必須加** `EXPLORE_UPSTREAM_REFRESH=1 FILET_EXPLORE_DB=$R/explore.db`，否則它只會空轉
> （2026-09-30 親踩：照舊指令等了 35 分鐘、`scanned 0`）。本節其餘內容保留供「快取檔遺失且 DB 也不可用」的情境。

**適用時機**：任何會讓正式機重啟後探索快照失效的部署——`EXPLORE_INDEX_VERSION` 升版、
`ExploreRow`／`WindowStats` 欄位改動（snapshot 讀回會因版本不符被丟棄）、或快取檔本身遺失。
一般部署（版本不變）不需要：`filet-api` 啟動會直接讀回舊快照（serve stale while revalidate）。

**原則**：冷建成本放本機承擔，正式機只接收成品。快照是公開鏈上資料的快取、不含任何機密，
可以直接搬。**順序固定：先裝快照，再重啟**（反過來重啟會先冷建、覆寫掉你剛裝的檔）。

```bash
# ── 本機（/Users/jim/projects/spark）：用新版程式對主網建一份完整快照 ──
# 用一組本機專用的絕對路徑（FILET_* 路徑必須絕對），候選池用預設 300，不要縮。
R=/Users/jim/projects/spark/var/localdemo; mkdir -p $R/state $R/exchange
rm -f $R/explore_index.json     # 舊版快照會被忽略，但先刪掉避免混淆
FILET_API_NETWORK=mainnet FILET_BUILDER_ADDR=<builder 位址> \
FILET_SIWE_DOMAIN=localhost FILET_SIWE_URI=http://localhost:3000 \
FILET_API_DB=$R/api.db FILET_KEYSVC_SOCK=$R/keysvc.sock FILET_PENDING_PATH=$R/pending.json \
FILET_EXCHANGE_DIR=$R/exchange FILET_STATE_BASE=$R/state FILET_LEADERS_PATH=$R/leaders.json \
FILET_FOLLOWERS_PATH=$R/followers.json FILET_ACCRUED_HISTORY_PATH=$R/accrued_history.jsonl \
FILET_EXPLORE_CACHE_PATH=$R/explore_index.json FILET_API_PORT=8700 \
uv run python -m scripts.run_api > $R/api.log 2>&1 &

# 等到 building:false（約 12–20 分鐘；HL 對本機 429 時會自動退避，只是變慢）
until curl -s "http://127.0.0.1:8700/api/public/explore?window=month" | grep -q '"building":false'; do sleep 15; done
# 驗收：版本＝新版 EXPLORE_INDEX_VERSION、rows 接近候選池數（少數地址讀不到會被跳過）
python3 -c "import json;d=json.load(open('$R/explore_index.json'));print(d['version'],len(d['rows']),d['total_scanned'])"
kill $(lsof -ti :8700 -sTCP:LISTEN)   # 建完就關

# ── 推到正式機（在「§3.2 rsync＋§4.2 build 完成、尚未重啟 filet-api」的時間點做）──
scp -i <金鑰路徑> $R/explore_index.json ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER:/tmp/explore_index_new.json
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
  P=$(systemctl show filet-api -p Environment | tr " " "\n" | grep FILET_EXPLORE_CACHE_PATH | cut -d= -f2)
  sudo cp -a "$P" "$P.bak-$(date -u +%Y%m%d)"                    # 舊快照留備份（回滾用）
  sudo install -o filet-api -g filet-api -m 644 /tmp/explore_index_new.json "$P"
  rm /tmp/explore_index_new.json
  sudo python3 -c "import json;d=json.load(open(\"$P\"));print(\"installed\",d[\"version\"],len(d[\"rows\"]))"'

# 然後才 §9.2 restart filet-api。驗收（重啟後 10 秒內）：
curl -s "https://trade.filet.app/api/public/explore?window=month" | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['building'],d['total_scanned'])"
# 預期：False 300（不是 True 0）。之後 TTL 到期背景重建會自然接手，不必人工介入。
```

**回滾**：`sudo cp -a "$P.bak-<日期>" "$P"` 再 restart；若回滾的程式版本也對不上這份快照的版本號，
就讓它冷建（回滾情境下可接受）。

**為什麼不在正式機上「先起新版再等它建完」**：正式機只有 2GB、與 follower 引擎共機，冷建期間
的 HL 呼叫與舊版 API 的流量疊在一起會拉高 429；而且 `filet-api` 是單一 unit，沒有藍綠切換可用。

### 5.8d ⭐ 推薦碼 opt-in（2026-09-19，Task 6）

<!-- 2026-09-19: watcher 代入 COPY_REFERRAL_CODE 的部署步驟，plan
docs/superpowers/plans/2026-09-19-referral-optin.md Task 6。 -->

**背景**：推薦碼**單一來源** `/etc/filet/referral.env`（`FILET_REFERRAL_CODE=XXXX`）。
`filet-api` 讀它發待簽原文（`GET/POST /api/me/referral*`）；`filet-auto-activate`
watcher 讀它，啟用新用戶時代入該引擎 env 的 `COPY_REFERRAL_CODE`。兩個 unit 都用
`EnvironmentFile=-/etc/filet/referral.env`（已內建於 repo 版 `deploy/filet-api.service`
與 `deploy/filet-auto-activate.service`，`-` 前綴＝檔案不存在不擋啟動）。**不是 secret**
（推薦碼本身是公開資訊），0644 即可，不必比照 `contact.env`／`telegram.env` 收斂權限。

(a) 建立 `/etc/filet/referral.env`：

```bash
echo "FILET_REFERRAL_CODE=<使用者提供的碼>" | sudo tee /etc/filet/referral.env
sudo chmod 644 /etc/filet/referral.env
```

(b) 兩個 unit 檔加 `EnvironmentFile`（若走 §5.1 的 `cp` 部署新版 unit 檔，這行已內建；
若走 `systemctl edit --full` 手改現行版，照 §5.1a 的備份還原慣例先備份再加）：

```bash
sudo cp -a /etc/systemd/system/filet-api.service \
  /etc/systemd/system/filet-api.service.bak-$(date -u +%Y%m%d)
sudo cp -a /etc/systemd/system/filet-auto-activate.service \
  /etc/systemd/system/filet-auto-activate.service.bak-$(date -u +%Y%m%d)
# 兩檔各加一行（緊接既有 EnvironmentFile= 那行之後即可）：
#   EnvironmentFile=-/etc/filet/referral.env
sudo systemctl daemon-reload
sudo systemctl restart filet-api
# filet-auto-activate 是 timer 拉起的 oneshot，不必手動 restart，下一次排程自然吃到新 env。
```

(c) 只影響**之後**啟用的 follower：既有已啟用的引擎 env 沒有 `COPY_REFERRAL_CODE`，
不受影響、行為不變（不重啟現有 `filet-follower@<id>`，也不回填舊 env）。

(d) 驗證：

```bash
# filet-api 進程確實讀到了
systemctl show filet-api -p Environment | tr ' ' '\n' | grep FILET_REFERRAL_CODE

# 新啟用用戶的 per-follower env 含代入值（watcher 跑過一輪之後）
grep COPY_REFERRAL_CODE /etc/filet/followers/<新啟用的 account_id>.env

# 鏈上驗證該用戶是否已被設定推薦人（引擎的 logger.info 不進 journal，見
# docs/architecture.md §7；用公開端點查最可靠）
curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
  -d '{"type":"referral","user":"<該用戶錶包位址>"}' | jq '.referredBy'
```

(e) 人工前置條件（不是部署步驟，是產品前提）：推薦人錢包需先在**主網**有 ≥ $10,000
累積成交量並在 Hyperliquid app 建碼——這是 Hyperliquid 官方的建碼門檻，本專案無法代勞。
未完成這一步就先填 `FILET_REFERRAL_CODE` 沒有意義：`setReferrer` 會收到
`Referral code not registered`（引擎端分類為 critical，見 `src/spark/filet/referral_apply.py`）。

(f) 換碼（2026-09-21 首次實跑，`JIMLAI1005` → `FILET`）：推薦碼不在程式碼裡，換碼＝改 env 檔＋重啟 `filet-api`。

```bash
# 0. 先確認新碼已在主網註冊在目標推薦人錢包下（stage 必須是 ready、code 必須等於新碼）
curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
  -d '{"type":"referral","user":"<推薦人錢包位址>"}' | jq '.referrerState'
# 1. 備份 → 覆寫 → 重啟 api（watcher 是 timer 拉起的 oneshot，下一輪自然吃到；dashboard 不必重啟）
sudo cp -a /etc/filet/referral.env /etc/filet/referral.env.bak-$(date -u +%Y%m%d-%H%M%S)
echo "FILET_REFERRAL_CODE=<新碼>" | sudo tee /etc/filet/referral.env && sudo chmod 644 /etc/filet/referral.env
sudo systemctl restart filet-api
# 2. 驗證（environ，不是 -p Environment）
sudo cat /proc/$(systemctl show filet-api -p MainPID --value)/environ | tr '\0' '\n' | grep FILET_REFERRAL_CODE
```

注意兩件事：(1) 已簽但尚未被引擎套用的 opt-in 記錄（`/var/lib/filet-exchange/referral_optin.json`）帶的是**舊碼**，
該帳號啟用時 `referral_apply` 會發 `referral_code_mismatch` critical（記錄碼比對在鏈上查詢**之前**），要請用戶重簽；
(2) 已在鏈上設成舊碼的用戶不受影響（Hyperliquid 推薦碼一經設定不可改），只有之後簽署的新用戶會走新碼。

### 5.8e ⭐⭐ Explore 背景刷新（scheduler／publisher，2026-09-20）

<!-- 2026-09-20: 2026-09-19 429 事故修法第二階段。第一階段（4295ece）已把請求觸發的重建拆掉，
探索榜凍結在磁碟快照；本節把背景刷新接上。plan：docs/superpowers/plans/2026-09-20-explore-rate-limit-refactor.md -->

**機制一句話**：filet-api 進程內一條 daemon thread（`explore-scheduler`）逐 job 向 HL 抓 state／portfolio／ledger／一頁 fills，
寫進 SQLite `FILET_EXPLORE_DB`；publisher 每分鐘有變更就把本地資料合成榜單、原子換版、寫回 `FILET_EXPLORE_CACHE_PATH`（v4 快照）。
所有 HL 呼叫走同一個權重限流器的 `explore` scope（子預算 `FILET_HL_EXPLORE_WEIGHT_CAP`，預設 300/分鐘；全域 900 留 300 給
follower 引擎與三個 timer——它們**不經**限流）。`GET /api/public/explore` 只讀本地，**永遠不會**觸發上游。

<!-- 2026-09-21 Task 7.4（觀測發現 O-1）：（7.4 前）較短的基礎類別週期下，嚴格優先級＋
沒有為 fills（一頁 120）保留額度，導致 fills 24 小時內不會推進。
Task 7.4 修法：週期放寬＋父子 scope 保留額度，見下方兩段。 -->

**週期（Task 7.4b，2026-09-21 起）**：基礎類別 state 每 **30 分鐘**、portfolio／ledger 每 **2 小時**
（各欄位 `as_of`／`fetched_at` 仍是真實抓取時間，只是抓取頻率變低）——比（7.4 前）舊週期更省權重，
把餘量留給 fills 保留額度（見下段）。scheduler 啟動後第一個 tick 會把舊積壓（`next_attempt_at` 早於
`now − period`）攤平到一個週期內重新排程，不會因為改週期而讓積壓一次性湧入。

**fills 增量週期（Task 7.9a，2026-09-21 使用者裁決；單一來源，`FILET_EXPLORE_FILLS_PERIOD_S`
＝ `ApiConfig.explore_fills_period_s`，預設 **6 小時**＝21600 秒）**：舊版把「多久對一個地址開一輪
fills 增量」的 4 小時字面值分開寫死在三處（scheduler 重排間隔、`explore_fills_sync.plan_page` 的
增量寬限期、詳情頁補排條件），三處各自漂移過。現在三處讀同一個 config 值，改一次全部一起變。
**容量算式（B8，Task 7.9b／7.9c 之後的完整版；2026-09-22）**——消化上限＝`explore_fills` 保留額度 120＝**每分鐘一次
fills 類預留＝60 次／小時**（正式機實測結構性上限，Task 7.4a/c；短頁結算後同一分鐘剩 99 塞不下第二次 120 預留）。這 60 次由
四種工作分：增量頁（`fills`）、遍歷頁（`fills_scan`：首次回補 initial／partial 每 24h 一次 partial_rescan）、核驗頁
（`fills_verify`：遷移產生，或狀態顯示 `evidence_unknown` 而無任何核驗工作時由對帳補建）、留存邊界探測（`probe`）。
**核驗與探測共用「輔助份額」**（Task 7.9d 使用者裁決）：雙方都有積壓時每 10 次**頁面准入**至少 9 次給增量／遍歷、至多 1 次給核驗＋探測
（以頁計，多頁核驗每頁都佔一次）；核驗逾期 2 小時只讓它在輔助類內排在探測前面，且兩者仍輪流，不觸發整批優先；fills 類無到期 job 時輔助可連續。需求／小時（穩態）≈ 增量 300/6h（**50**）＋新增候選 initial（≈1×1.2 頁）＋多頁增量（重度帳戶，
量測）＋partial 重掃（現況 4 列/日 × ~5 頁 ≈ 1/小時）＋核驗（遷移後一次性 129 列 × ~1.2 頁，靠 2h 有界等待最慢 ~11 天、fills 空檔會更快）
＋探測（≤ 6/小時）。**選 6 小時而非更短**：4 小時＝75/小時已超上限；6 小時＝50 才留出約 10/小時給多頁、重掃、核驗與探測。
主線程整合模擬（正式機 287 列快照、fake HL、同一個每分鐘一次預留模型，3 天）：partial_rescan 3 次、核驗 129→0 用時 49 小時且單件
最長等待 1.82 小時、六種 job 最老到期皆有界、探測佔 fills 類 5.8%——修前（7.9b）同一模擬 1 天內錯誤重掃 2,174 次、核驗零推進。
短於 1 小時（`FILET_EXPLORE_FILLS_PERIOD_S` 啟動時驗證 ≥ 3600）在任何多頁增量情境下都會立即觸頂。
部署後以取樣器 v3 的 `scan`／`evidence`／`inc_freshness`／`cross_round` 欄位對照本算式：`fills_verify` 積壓應單調遞減、
`evidence_unknown` 只因核驗完成而減少、`fills_scan` 列數增速 ≈ 新增候選＋partial 重掃（不得每輪成長）。

**保留額度（Task 7.4a/c，2026-09-21，fills 類別級飢餓修法）**：`explore`（父，300）底下切兩個保留額度子
scope——`explore_base`（state／portfolio／ledger，≤180）與 `explore_fills`（一頁 fills，保證 120＝每分鐘至少
一頁）。有 fills 待處理時基礎類別走 `explore_base`、fills 走 `explore_fills`；無 fills 待處理時基礎類別改走
父 scope `explore`（可借滿 300）。`GET /api/ops/health` 的 `hl_budget.used` 會看到 `explore_base`／
`explore_fills`／`explore`（父，合計）三把數字；`explore_budget_note` 是固定說明文案，重述同一段機制。

**環境變數（全部走 drop-in，不動 unit 主檔）**：

| 變數 | 值 | 說明 |
|---|---|---|
| `FILET_HL_GLOBAL_WEIGHT_CAP` | `900` | 已在 `hl-budget.conf`（4295ece 部署） |
| `FILET_HL_EXPLORE_WEIGHT_CAP` | `300` | 同上；`explore` 父 scope 上限 |
| `FILET_HL_EXPLORE_BASE_WEIGHT_CAP` | `180` | Task 7.4c 新增；`explore_base` 保留額度上限（base+fills ≤ explore，啟動時驗證） |
| `FILET_HL_EXPLORE_FILLS_WEIGHT_CAP` | `120` | Task 7.4c 新增；`explore_fills` 保留額度上限（保證每分鐘至少一頁 fills） |
| `FILET_EXPLORE_FILLS_PERIOD_S` | `21600` | Task 7.9a 新增；fills 增量週期單一來源（同時決定 scheduler 重排間隔／增量寬限期／詳情頁補排條件），啟動時驗證 ≥ 3600 |
| `FILET_EXPLORE_DB` | `/var/lib/filet-api/explore.db` | SQLite WAL；落在既有 `ReadWritePaths`。刷新開啟時**必填**（缺 → 拒絕啟動，訊息含兩個 env 名） |
| `EXPLORE_UPSTREAM_REFRESH` | `0`／`1` | 預設 `0`＝不起 thread、榜單維持快照；`1`＝起背景刷新 |

```bash
# 0) 開 flag 前先備份目前的快照（換版門檻若卡住，至少能手動回退看得到舊榜單；
#    Task 3.5 C2 修法：發布門檻本身已經會擋住「幾乎全空」的換版，這份備份是
#    額外一層，防的是備份腳本人為失誤或磁碟層面的意外）：
sudo cp /var/lib/filet-api/explore_index.json /var/lib/filet-api/explore_index.json.pre-refresh.bak
# 1) drop-in（第二次部署先設 0，觀察 hl_budget 24 小時再改 1）
sudo tee /etc/systemd/system/filet-api.service.d/explore-refresh.conf >/dev/null <<'EOF'
[Service]
Environment=FILET_EXPLORE_DB=/var/lib/filet-api/explore.db
Environment=EXPLORE_UPSTREAM_REFRESH=0
EOF
sudo systemctl daemon-reload && sudo systemctl restart filet-api.service
# 2) 有效值（不要 grep 主檔；⚠️ 全量 Environment 含 TG token，只 grep 這幾個 key）
systemctl show filet-api -p Environment --value | tr ' ' '\n' | grep -E '^(FILET_EXPLORE_DB|EXPLORE_UPSTREAM_REFRESH|FILET_HL_|FILET_EXPLORE_FILLS_PERIOD_S)'
# 3) 開啟刷新：把 EXPLORE_UPSTREAM_REFRESH 改 1 → daemon-reload → restart；journal 應出現 thread 啟動、之後無 Traceback
sudo journalctl -u filet-api --since '5 min ago' --no-pager | grep -iE 'explore|traceback' | tail -20
# 4) DB 檔會由 filet-api 自建；權限應為 filet-api 0600（WAL 會多 -wal／-shm 兩檔）
sudo ls -l /var/lib/filet-api/explore.db*
```

**觀測（admin session，`GET /api/ops/health`）**：
- `hl_budget`：`used.explore` 任一分鐘 ≤ 300、`counters.rate_limited` 不遞增、`paused_remaining_s.explore` 為 0。
  `wait_ms.{scope}`（P6 Task 6.3，D15）：按 scope 的等待額度時間 p50/p95/max（毫秒，樣本數 `n`）——
  `interactive` 的 p95 若持續偏高，代表使用者請求常常在排隊等額度。
  `http.{scope}.{class}`（同上）：每個 scope 的 HTTP 結果計數，含 `2xx/4xx/429/5xx/timeout/conn_error/
  budget_exhausted/scope_paused`，**每次重試各計一次**——不是「發生過幾種錯誤」而是「發生過幾次」。
  `follower_budget_note`：`follower 引擎同主機同出口 IP、不經本限流器、獨立計數；本頁零 429 不證明引擎受保護；
  看 journalctl -u 'filet-follower@*'`——**follower 引擎的限流關係是未結案項目**，本節與本 flag 都不改引擎程式，
  這句話只是把「看不到的地方」講清楚，不是「已驗證安全」。
- `dashboard_latency`（P6 Task 6.3，D15）：`/api/me/dashboard` 端點耗時 p50/p95/max（毫秒）＋樣本數 `n`；
  `n=0` 時三個百分位皆 `null`（還沒量到，不是延遲為 0）。
- `explore_refresh`：`enabled`、`last_tick_at` 持續前進、`last_result` 多為 `ran:*`／`idle`、`queue_depth` 由高走低、`oldest_due_age_s` 不無限成長。
- `explore_publisher`（P6／D12 之後：**沒有發布門檻**，舊版「候選覆蓋率不足門檻就擋下換版」的判準與其對應計數器已整組刪除——
  只要候選來源有效、組版成功就發布，即使 eligible 掉到個位數甚至 0 也正常換版，見 plan P6 契約 C）：
  `last_published_at` 每分鐘級前進、`failures` 為 0；`source_failures` 不遞增（遞增＝候選來源整批故障，例如
  `active_candidates()` 回空——這時 publisher 保留最後一次成功發布的舊版、不覆寫快照）；
  `last_skip_reason` 平時為 `null`，出現值（例如 `"no_active_candidates"`）代表最近一次來源故障的原因。
- `explore_index`：`built_at` 前進（不再是 2026-09-19T15:00）、`rows` ≈ 候選數（eligible＋pending，D13 三態）。
- `explore_store`：各表列數；`completeness` 分佈從 backfilling 逐步轉 complete／partial。
- 公開端點：`/api/public/explore` 的 `published_at` 前進、`initializing=false`；D13 之後榜單同時含
  `eligible`（合格）與 `pending`（成交資料不足以判定，非不合格）兩組，冷啟動期間 rows 多數落在 pending 屬正常，
  不是門檻卡住。
- **冷啟動時間預期**：300 候選池首次全量抓齊 state(2)＋portfolio(20)＋ledger(20) 需要
  約 (2+20+20)×300 = 12,600 weight，explore 子預算 300/分鐘 → 理論下限 42 分鐘；
  **本機 10 分鐘主網實跑**（`docs/superpowers/research/2026-09-20-explore-refresh-observation.md`）
  只抓到 39 個 portfolio／10 分鐘（state 優先、fills 分食同一預算）。D12 之後沒有換版門檻，
  publisher 每分鐘就會用目前已抓到的資料換版一次（大部分列先以 `pending` 出現），
  完整輪替（多數候選轉 eligible／ineligible）預期需要 60–80 分鐘；在此之前
  `/api/public/explore` 持續有回應（部署當下若是空 DB 冷啟，就是舊快照或 `initializing=true`），
  `pending` 佔多數是預期行為，不是故障。
判準（工程原則 #6）：**程序活著 ≠ 在工作**——`last_tick_at` 不動或 `built_at` 不動就是 unhealthy，不管 `systemctl` 說什麼。

**部署後 15–30 分鐘檢查（Task 7.4c，父子 scope 保留額度是否生效）**：
- `explore_refresh.fills_pages_total` 遞增（不是卡在 0）；`explore_refresh.last_fills_at` 持續前進。
- `sqlite3 /var/lib/filet-api/explore.db "select address, updated_at from fills_sync order by updated_at desc limit 10"`
  要看到**多個不同地址**的 `updated_at` 更新（不是同一個地址反覆佔用）。
- `explore_refresh.oldest_due_age_s` 回落（不再單調成長）。
- `hl_budget.used.explore` 任一分鐘 ≤ 300（父 scope 上限不因切了子 scope 而失效）；
  `hl_budget.used.explore_base`／`used.explore_fills` 分別 ≤ 180／≤120。
- `explore_refresh.base_scope_in_use`：有 fills 待處理時應為 `"explore_base"`，fills 清空後應轉回 `"explore"`。

**觀測期重新起算**：本次部署（週期放寬＋父子 scope 保留額度）會改變 fills 推進速度與基礎類別抓取節奏，
上線後 24 小時觀測期（P7）從這次部署完成、`flag=1` 生效的時間點**重新起算**，不沿用前一輪的觀測時間窗。

**第七次部署程序（Task 7.9a–7.9e；schema v2→v3，2026-09-22 起）**：
```bash
# 0) 備份（WAL 模式下用 sqlite backup API，不要直接 cp）
sudo python3 - <<'EOF'
import sqlite3
src=sqlite3.connect("file:/var/lib/filet-api/explore.db?mode=ro", uri=True)
dst=sqlite3.connect("/var/lib/filet-api/explore.db.pre-79.bak"); src.backup(dst); dst.close()
EOF
sudo chown filet-api:filet-api /var/lib/filet-api/explore.db.pre-79.bak && sudo chmod 600 /var/lib/filet-api/explore.db.pre-79.bak
sudo cp -p /var/lib/filet-api/explore_index.json /var/lib/filet-api/explore_index.json.pre-79.bak
# 1) drop-in 加週期變數（單一來源，見上方週期段）
sudo sed -i '/^Environment=EXPLORE_UPSTREAM_REFRESH/a Environment=FILET_EXPLORE_FILLS_PERIOD_S=21600' /etc/systemd/system/filet-api.service.d/explore-refresh.conf
sudo systemctl daemon-reload
# 2) 換取樣器 v3（scratchpad obs_sample_v3.py → /home/ubuntu/explore-obs/sample.py；cron 不變）
# 3) restart filet-api（migration 在啟動時自動跑：ALTER 各自冪等、列迴圈與版本更新同一顯式交易；失敗整批回滾、version 仍 2）
sudo systemctl restart filet-api.service
# 4) 部署後檢查（前 15 分鐘）
sudo python3 -c "import sqlite3; c=sqlite3.connect('file:/var/lib/filet-api/explore.db?mode=ro', uri=True); print(c.execute('select version from schema_version').fetchone(), c.execute('select kind,status,count(*) from fills_scan group by 1,2').fetchall(), c.execute('select sum(evidence_unknown), sum(coverage_gap), sum(inc_from_ms is null) from fills_sync').fetchone(), c.execute('select kind,count(*) from refresh_job group by 1').fetchall())"
sudo journalctl -u filet-api --since '10 min ago' --no-pager | grep -iE 'traceback|對帳|reconcile|migration' | tail -10
```
預期：version 3；`fills_scan` 列數＝`fills_sync` 列數（backfilling 列轉 running initial、其餘 done）；`inc_from_ms` NULL＝0；`fills_verify` job ≈ 無可追溯證據的 complete／partial 列數（正式機快照估 129），`next_attempt_at` 攤在 48 小時內；journal 出現一行啟動對帳（`inactive_jobs_deleted` ≈ 退池地址殘留 job 數、`resume_running` 0）。
**部署可見影響（使用者裁決，符合契約，不以維持合格數為目標）**：對外 `complete` 會由 ~215 降到「有可追溯證據」的列數（快照估 129 保留、129 降為 partial／`evidence_unknown`），探索頁合格數隨之下降；核驗依輔助份額推進（每 10 頁 ≤1，估 26 小時以上），`verify_needed.rows` 歸零才算核驗完成（`verify_remaining` 只是 job 列數）。
**觀測門檻（至少一個完整 6 小時增量週期）**：取樣器 v3 的 `cross_round.advanced_at_least_once_cum` 在 6–7 小時內覆蓋全部有 sync 的 active 地址；`scan.verify_backlog` 與 `evidence.unknown`（active）單調遞減；`fills_scan` 列數增速 ≈ 新增候選＋partial 重掃（不得每輪成長）；health `explore_refresh` 的 `scan_job_dropped`／`scan_job_dropped_kind_mismatch`／`reconcile_errors`／`scan_writeback_*` 不遞增、`verify_job_deferred` 有界、`due_by_kind` 六種 kind 不單調上升；零 429／Traceback；follower 心跳正常。
**回退**：程式回退照 §9.3；DB：停 filet-api → `install -o filet-api -g filet-api -m 600 explore.db.pre-79.bak explore.db`（刪 `-wal`／`-shm`）→ 起服務（舊程式讀 v3 DB 會因多表多欄而照常運作，但 v3 資料語義不會被舊版維護，回退後應視為只端快照）。

**停用刷新**：`EXPLORE_UPSTREAM_REFRESH=0` → daemon-reload → restart。榜單維持最後一次發布的快照（v4）。SQLite 資料保留，再開啟時 cursor 續接。

**回退**：程式回退照 §9.3 以 commit 為單位；**不要**重新啟用舊的請求觸發重建（程式已刪除，D6）。`explore.db` 與 drop-in 留著無害。
榜單資料回退：publisher 每次覆寫 `explore_index.json` 前會留 `.prev`（上一版，每分鐘輪替）與 `.daily`（每 24 小時至多輪替一次、≥24 小時前的版本（未經品質驗證）），
首次由 v3 轉 v4 時另留 `.v3.bak`；要回到某版就把對應檔案 `install` 回原名後 restart（`EXPLORE_UPSTREAM_REFRESH=0` 時不會再被覆寫）。
P6（D12）之後**沒有發布門檻**，不會有「擋下」這件事；只有候選來源整批故障（保留舊版）才會有 journal
訊息 `explore publisher：候選來源整批回空（第 N 次），榜單維持舊版`——對應 `explore_publisher.source_failures` 遞增。

### 5.8f ⭐⭐⭐ 第八次部署程序（schema v4、左界證據判準、輔助份額臨時加速；**跟單中，加倍小心**）

<!-- 2026-09-22: explore fills 覆蓋判準修正與吞吐重分配。plan
docs/superpowers/plans/2026-09-22-explore-fills-coverage-verdict-fix.md Task 9（D-A～D-I）。
commit 範圍 dc76440（上一次已部署版本）..HEAD。 -->

> 🛑 **正式機上已有第一個真實用戶正在跟單。** 本節每一步的第一約束是「不得干擾
> `filet-follower@*`」：本次只重啟 `filet-api`，follower 是獨立 unit、不經 `hl_budget`
> 限流器，理論上不受影響，但共用同一顆出口 IP 的 HL 權重配額——任何一步觀察到
> follower 異常或 429，**立即回退**，不等觀測期結束、不猶豫。

**這次動了什麼**：`filet-api` 啟動時會把 `/var/lib/filet-api/explore.db` 從
schema v3 自動遷移到 v4（`ExploreStore._migrate_v3_to_v4`，原子＋冪等，只撤銷依賴
舊判準的**結論**，`fills` 原始成交與遍歷游標一筆不少，見 plan「背景：根因與證據」
與「使用者裁決 D-G」）；覆蓋結論改由三項證據合成（`scan_verdict`：左界證據＋
無未解缺口＋抵達固定終點），對外 `complete` 的判定會大幅改變。`EXPLORE_INDEX_VERSION`
本次維持 **4 不變**（不是本次修法的一部分），但覆蓋結論變動仍會讓現有快照的
`fills_coverage` 大量過期，適用 §5.8c 的「重啟前預熱」程序。

#### Step 1：部署前基線（D-I，全部輸出留存，貼進部署紀錄）

```bash
# 1a) 有沒有任何 unit 已經是 failed（部署後才能對照「是不是我造成的」）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'sudo systemctl --failed --no-pager'
# 預期：0 loaded units listed

# 1b) follower 存活與每個 instance 的啟動時間（部署後要逐一比對，時間戳必須相同）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
  systemctl list-units --all "filet-follower@*" --no-legend | awk "{print \$1}" | while read u; do
    echo "=== $u ==="
    systemctl is-active "$u"
    systemctl show "$u" -p ActiveEnterTimestamp
  done'
# 記下每個 unit 的 ActiveEnterTimestamp——部署後必須逐一相同（follower 完全沒被重啟）

# 1c) follower 最近一次成功對帳的時間（不要求逐字比對，只要「部署後仍在推進」）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo journalctl -u 'filet-follower@*' --since '2 hours ago' --no-pager | grep -i '對帳\|reconcile' | tail -5"

# 1d) 觀測取樣器最後一筆（外部工具，見 §5.8e「取樣器」；不在 repo 內）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'tail -1 /home/ubuntu/explore-obs/samples.jsonl | python3 -m json.tool' \
  | tee /tmp/pre-v4-sample.json
# 記下 .public（coverage_counts 等對外分佈）、.scan（遍歷軌進度）、
# .overdue_by_kind（各 job kind 的逾期分佈）三段——部署後拿新的一筆比對

# 1e) DB 備份（WAL 模式，用 sqlite backup API，不要直接 cp——同 §5.8e 第七次部署程序）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo python3 - <<PY
import sqlite3
src = sqlite3.connect("file:/var/lib/filet-api/explore.db?mode=ro", uri=True)
dst = sqlite3.connect("/var/lib/filet-api/explore.db.pre-v4.bak")
src.backup(dst); dst.close()
PY
sudo chown filet-api:filet-api /var/lib/filet-api/explore.db.pre-v4.bak
sudo chmod 600 /var/lib/filet-api/explore.db.pre-v4.bak'
# 驗收：檔案存在且非空
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'ls -l /var/lib/filet-api/explore.db.pre-v4.bak'

# 1f) 現有 drop-in 的 FILET_EXPLORE_* 現值——⚠️ 不要印整段 Environment（含 TG token），
#     只 grep 這幾個 key：
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "systemctl show filet-api -p Environment --value | tr ' ' '\n' | grep FILET_EXPLORE_"
# 記下現值（部署後用來確認哪些是新增、哪些是沿用）
```

#### Step 2：快照預熱（§5.8c，本次覆蓋結論大量變動，必做）

本次覆蓋結論的變動幅度遠大於一般部署（`complete` 的判定條件整個換了），會讓現有
`explore_index.json` 快照裡的 `fills_coverage` 大量顯示過期資訊。依 2026-09-05 使用者
裁決「以後一律照此」：**先在本機用新版程式建好 300 池快照，`install` 到正式機快取
路徑，再重啟 `filet-api`**，不讓正式機冷建期間掛著舊的錯誤覆蓋結論。完整步驟照
§5.8c 原文執行，不在本節重複；本節只補一句：§5.8c 的「本機建快照」那一步用的是
**本節要部署的這個 commit**（含 Task 1–8b 全部改動）。

#### Step 3：env 變動（drop-in，`/etc/systemd/system/filet-api.service.d/`）

以下逐項對照 `src/spark/publicapi/config.py` 的實際讀取（本表由
`grep -n "FILET_EXPLORE_\|FILET_HL_" src/spark/publicapi/config.py` 核對，見 Task 9
驗收證據）：

| 變數 | 動作 | 值 | 語義變化 |
|---|---|---|---|
| `FILET_EXPLORE_FILLS_PERIOD_S` | **值不變** | `21600`（沿用） | ⚠️ 語義改變：不再是「唯一的全域週期」，改為**前 50 名熱門位址**的固定週期＝`MIN_PERIOD_S`（`config.py` `explore_fills_period_s`）。非熱門位址（含重啟後名次快取尚空的情形）改依成交速率算週期，下界是程式常數 `MIN_PERIOD_COLD_S=3600`（Task 10 W1 裁決：一頁不變式贏過任意下界，**不由 env 控制**），上界 `FILET_EXPLORE_FILLS_MAX_PERIOD_S`。drop-in 不必改值。 |
| `FILET_EXPLORE_FILLS_MAX_PERIOD_S` | 新增（可不設） | `86400` | 週期公式的**上界**；不設時預設即 86400（`MAX_PERIOD_S`），語義相容，不設也不影響行為。 |
| `FILET_EXPLORE_SPECIAL_SERVE_RATIO` | 新增 | `3` | D-C：暫時把探測／核驗的輔助份額比例從預設 9:1 調緊到 3:1，加速遷移後 137 個 `left_boundary='unknown'` 位址取得左界證據（預設 9 是 2026-09-21 使用者既有裁決，**不得更動**，此覆寫只在到期前生效）。 |
| `FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL` | 新增 | `2026-09-24T00:00:00Z` | 到期時間（ISO8601 UTC，尾碼 `Z`）。逾期或缺漏由 `ExploreScheduler._special_serve_ratio` **自動**回預設 9（fail-safe，見 `explore_scheduler.py:432-441`）——**不必人工移除**這兩個 env，但到期後可以清掉。 |
| `FILET_HL_EXPLORE_WEIGHT_CAP` / `FILET_HL_EXPLORE_BASE_WEIGHT_CAP` / `FILET_HL_EXPLORE_FILLS_WEIGHT_CAP` | **完全不動** | 沿用現值（300／180／120） | Task 6（子預算可借用）已被使用者裁決放棄——實測零效益（base p50=164/p95=180 貼頂、`explore_fills` 有效上限仍 120 權重/分＝60 頁/小時、`total_fills_pages` 53→53 零差異），程式碼已 revert。**這三個 cap 的語義仍是硬上限**，本次部署不得把它們寫成或理解成「floor」。 |

```bash
# 部署前先 grep 現有 drop-in，確認沒有任何本次改動後已無讀取者的 env
# （判讀：drop-in 裡出現的每個 FILET_EXPLORE_*／FILET_HL_EXPLORE_* key，
#   必須能在 config.py 的 grep 結果裡找到同名讀取點；找不到就是死旋鈕，先移除再部署）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'sudo grep -h "^Environment=FILET_EXPLORE_\|^Environment=FILET_HL_" \
    /etc/systemd/system/filet-api.service.d/*.conf'

# 寫新 drop-in（沿用既有 explore-refresh.conf／accrued-history.conf 的分檔慣例，
# 這次改動獨立成一個檔，回退時整檔刪掉即可，不動其他 drop-in）：
sudo tee /etc/systemd/system/filet-api.service.d/explore-v4-verdict.conf >/dev/null <<'EOF'
[Service]
# FILET_EXPLORE_FILLS_PERIOD_S 沿用既有 explore-refresh.conf 的 21600（下界，語義改變見上表）
Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO=3
Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL=2026-09-24T00:00:00Z
EOF
sudo systemctl daemon-reload
```

> **實際執行順序（2026-09-22 第八次部署，與 §5.8c 的差異，之後照此）**：新架構的榜單由 publisher 每分鐘
> 從 `explore.db` 合成，**先裝快照再 restart 會在 restart 前被覆寫**。實際做法：rsync → 寫 drop-in →
> `stop filet-api` → 裝快照 → `start filet-api`（間隙 3 秒）。快照的來源也不是 §5.8c 的本機對主網冷建
> （新架構下要數小時且覆蓋率更差），而是**把剛做好的 `explore.db.pre-v4.bak` 拉到本機、用新程式開啟
> （自動遷移 v4）、讓 publisher 從完整資料合成**——第一個 tick 就發布，HL 呼叫走本機 IP。成品與正式機
> 同源一致（`max_dd`／`live_days` 逐項相同，只有筆數門檻因覆蓋變 partial 而由不合格轉待確認）。

#### Step 4：只重啟 `filet-api`

```bash
# 部署 rsync（§3.2）與快照安裝（Step 2 / §5.8c）都完成之後才重啟：
sudo systemctl restart filet-api.service
sudo systemctl status filet-api.service --no-pager   # 確認 active

# ⚠️ 不重啟、不 reload、不觸碰 filet-follower@* 與四個 timer
#（filet-perf-series／filet-leaderboard／filet-daily-report／filet-auto-activate 的 timer 不動）

# 立即比對 follower 未被牽連：把下面每一行的輸出跟 Step 1b 記下的值逐一比對，必須完全相同
systemctl list-units --all 'filet-follower@*' --no-legend | awk '{print $1}' | while read u; do
  echo "=== $u ==="; systemctl show "$u" -p ActiveEnterTimestamp
done
```

不符（任何一個 follower 的 `ActiveEnterTimestamp` 變了）→ **立即回退**（Step 7），
不要先排查——`filet-api` 理論上不該動到 follower，一旦動到代表對「重啟範圍」的假設
本身錯了，優先保用戶資金安全。

#### Step 5：遷移報告核對

啟動日誌必定印出一行（`explore_store.py:809`，`logger.warning`——**這條會進
journald**，root logger 預設停在 WARNING，一般 `logger.info` 不會進，但這行是刻意用
`.warning` 讓它在部署當下一定看得到）：

```bash
sudo journalctl -u filet-api --since '5 min ago' --no-pager \
  | grep "schema v3→v4 遷移完成"
```

預期格式：`explore store: schema v3→v4 遷移完成（D-G 工作量報告）：{'before': {...},
'after': {...}, 'work': {...}}`。Task 4 Step 5 在正式機複本上實跑過兩次（2026-09-22
08:24 UTC，數字一致）：

```
before {backfilling 83, complete 300, partial 14}
after  {backfilling 97, complete 135, partial 165}
work   {probes_needed 198, scans_to_resume 97, verify_needed 0, rescans_deferred ≈165}
```

`rescans_deferred`（Task 10 W2 新增）＝被撤銷結論的那批列，遷移把它們的 `fills_scan.finished_at`
設成遷移當下，讓便宜的獨立探測路徑先有 24 小時處理（1 頁探測＋就地重算），而不是立刻排
165 次 30 天整窗重掃。應與 `after.partial` 同量級；若為 0 而 `after.partial` 不為 0 → 回退。

**判讀**：正式機部署當下的數字會因為這段時間新增候選／既有遍歷推進而**漂移**，
要求「同量級」（`complete` 掉到 1xx～低 2xx、`partial` 升到 1xx、`verify_needed`
應為 **0**——這是 schema v4 遷移吸收了根因 3 的 131 個待核驗列的直接結果），
不是逐字相等。若 `after.complete` 遠高於 `before.complete`、或 `verify_needed` 明顯
不是 0、或整行沒出現 → **立即回退**。

同一段啟動流程還會看到約 131 則（正式機部署當下數字可能不同）
`explore scheduler: 丟棄 <地址> 的 fills_verify job——證據已由別的遍歷補齊`
（`explore_scheduler.py:1203-1204`，`logger.info`）——**這是正常的，不是錯誤**。
但這條是 `.info`，**不會**進 journald（root logger 停在 WARNING）；要確認的話改查
DB：

```bash
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo python3 -c \"import sqlite3; c=sqlite3.connect('file:/var/lib/filet-api/explore.db?mode=ro', uri=True); print(c.execute(\\\"select kind, count(*) from refresh_job where kind='fills_verify'\\\").fetchall())\""
```

預期：隨部署後推進，這個數字**單調遞減到 0**（不是立刻為 0——遷移只是把大部分待核驗列
改判為「缺左界證據」而不再需要核驗，殘留的極少數仍走 verify 軌）。

#### Step 6：部署後觀測門檻（至少涵蓋一個完整 24 小時重排週期，D-I）

| 指標 | 來源 | 門檻 | 不達標的動作 |
|---|---|---|---|
| follower 存活與對帳 | `journalctl -u 'filet-follower@*'`；`ActiveEnterTimestamp` | 無新增失敗、未重啟、與 Step 1b 一致 | **立即回退** |
| 429 | `samples.jsonl` 的 `api.r429_15m` | 連續 2 小時為 0 | **立即回退** |
| Traceback | `api.traceback_15m` | 連續 2 小時為 0 | **立即回退** |
| explore 父 scope／全域權重 | `GET /api/ops/health` 的 `hl_budget.used.explore`／`used.global`——⚠️ 需**管理員錢包登入的瀏覽器 session**（`_require_admin`，同 §5.8e「觀測（admin session）」），ssh 拿不到；限流器狀態只在進程內、DB 沒有 | 任一分鐘 explore ≤ 300、global ≤ 900 | 立即回退。無法登入時以下一列的 429 為替代觀測——超額唯一的外顯症狀就是 429 |
| 探測進度（左界證據是否真的在落地） | DB：`select left_boundary, count(*) from fills_sync group by 1`（唯讀開啟，同 Step 5 那條的寫法） | 部署後 2 小時內 `unknown` 數**開始下降**、`earlier_fills_seen`／`no_earlier_activity` 上升；遷移當下基線約 `unknown 262`／`earlier_fills_seen 135` | 不動 → 查候選查詢（`_PROBE_CANDIDATE_WHERE`）是否真的挑得到人——Task 8b 就是釘死這條鏈的測試；harness 實測（300 地址競爭、seed 20260922）20 個遷移列 **6.5 小時** 全部翻身（1h=2、3h=8、5h=15、6h=19、6.5h=20）；正式機 137 個、輔助份額 3:1，預期量級為十餘小時 |
| `fills` 類 overdue 是否收斂 | `samples.jsonl` 的 `overdue_by_kind`（取樣器目前只有 `fills`／`fills_scan`／`fills_verify` 三個 fills 類 kind，**沒有** `probe`） | 24 小時內三個 kind 的 `overdue_p95_s` 不得單調上升；`fills_verify` 對應的 `refresh_job` 列數（Step 5 那條查詢）單調遞減到 0 | 查是否被 base 類飢餓（`explore_base`／`explore_fills` 保留額度是否各自貼頂），不要調 `WEIGHT_CAP`（Task 6 已放棄） |
| 對外 complete 曲線 | `public.coverage_counts.complete`（取樣器） | 24 小時內**單調上升**（部署當下會先從約 219 掉到約 135——那是遷移撤銷舊判準結論的預期一步，不是退化），且之後不得出現「一次性暴增又打回」——那代表結論來源不只一個（Task 3b／8 的不變式被破壞） | 查 `scan_verdict` 的呼叫點是否仍只有 `explore_scheduler.py`／`explore_store.py` 兩處（Task 8 以結構性斷言釘死） |
| base 逾期 | `overdue_by_kind.state.overdue_p95_s` | < 1800 | 調高 base 類優先序（不動 `WEIGHT_CAP`） |
| 高頻非熱門位址數（W1 副作用觀測） | DB：`select count(*) from fills_sync s join fills_scan sc on sc.scan_id=s.scan_id join candidate c on c.address=s.address and c.active=1 where sc.observed_to_ms>sc.observed_from_ms and sc.fills_in_window*3600000.0/(sc.observed_to_ms-sc.observed_from_ms) >= 267` | 遷移當下 2；若 ≥ 25 代表增量需求逼近 30 頁/小時 | 回報使用者裁決是否調 `MIN_PERIOD_COLD_S`（程式常數） |

⚠️ **本表已移除舊版「遍歷軌頁面占比 ≥ 0.5」門檻**——Task 7b 已證明它不是穩定性質
（政策改為對增量需求設下界，而非維持固定占比；沿用舊門檻會在正常運作下誤報）。

> 「至少一個完整 24 小時重排週期」是因為 `FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL`
> 訂在部署後約 1–2 天內到期（視實際部署時間而定，到期後輔助份額比例自動回 9:1）；
> 24 小時觀測窗要涵蓋「加速期」與「回到預設後」兩種狀態，才能確認到期自動恢復
> 真的生效（不是靠人工記得移除）。

#### Step 7-pre：先試「只停背景工作」——比整體回退更輕的第一道階梯

適用情境：探索背景刷新出現異常（429、積壓不收斂、探測不落地、遷移報告數字合理但排程行為不對），
**但資料沒有損壞、follower 正常**。此時不必回退程式碼與 DB，先把背景工作獨立關掉，
快照照常端出、v4 遷移結果保留：

```bash
# 1) 把 EXPLORE_UPSTREAM_REFRESH 改成 0（既有 drop-in explore-refresh.conf；只改這一個值）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'sudo sed -i "s/^Environment=EXPLORE_UPSTREAM_REFRESH=1$/Environment=EXPLORE_UPSTREAM_REFRESH=0/" \
     /etc/systemd/system/filet-api.service.d/explore-refresh.conf
   sudo systemctl daemon-reload
   sudo systemctl restart filet-api.service
   systemctl show filet-api -p Environment --value | tr " " "\n" | grep EXPLORE_UPSTREAM_REFRESH'
# 預期：EXPLORE_UPSTREAM_REFRESH=0；scripts/run_api.py:95 為 0 時不啟動 explore-scheduler thread

# 2) 確認快照仍在端、follower 未動
curl -s "http://127.0.0.1:8700/api/public/explore?window=month" \
  | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['building'],d['total_scanned'])"   # False 300
# follower：照 Step 1b 比對 ActiveEnterTimestamp
```

效果：`/explore` 停在部署後的最後一版快照（遷移後約 135 個 complete），不再消耗任何 HL 權重；
follower 與四個 timer 完全不受影響。恢復＝把值改回 1、`daemon-reload`、`restart filet-api`。
這一步**不會**還原 DB 到 v3——若判斷需要回到舊判準，才走 Step 7。

**已預演（2026-09-22，本機）**：`tests/test_run_api_wiring.py` 釘住「`EXPLORE_UPSTREAM_REFRESH=0`
時 scheduler thread 不啟動、publisher 仍接上」；正式機當下值為 1。

#### Step 7：回退（獨立成立，不需要回頭讀其他段）

**已預演（2026-09-22，本機，正式機 08:24 UTC 複本）**：v3 備份（sqlite backup API）→ 新程式開啟自動遷移到
v4 → 清 `-wal/-shm`、用備份覆蓋 → **用上一次已部署的程式碼 `dc76440` 開啟**：版本 3、`fills` 1,051,273 筆、
舊 reason 值 179 列原封不動。步驟順序（先還原 DB、再回退程式碼）正確。

任何一項達到「立即回退」門檻，或觀測期內出現任何未預期的 follower 異常，依下列步驟：

```bash
# 1) 停 filet-api（follower 不動）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'sudo systemctl stop filet-api.service'

# 2) 還原 DB（用 Step 1e 備份的複本；WAL 檔一併清掉避免舊 -wal 套用到還原後的檔案）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo rm -f /var/lib/filet-api/explore.db-wal /var/lib/filet-api/explore.db-shm
sudo install -o filet-api -g filet-api -m 600 \
  /var/lib/filet-api/explore.db.pre-v4.bak /var/lib/filet-api/explore.db'

# 3) 還原上一版程式碼（本機驅動，§9.3 的標準模型：回退＝本機切舊 commit → 重跑 §3.2 rsync）
cd /Users/jim/projects/spark
git status --porcelain            # 必須是空的
git checkout dc76440              # dc76440 = 本次修法之前、上一次已部署的版本（第七次部署，7.9a-7.9e）
git describe --always --dirty     # 驗收：印出的就是即將回退部署的版本
# 回 §3.2 從頭整節跑一遍（兩段 rsync、chown ubuntu → uv sync → chown root），
# 完成後 git checkout 回原本的開發分支（§9.3 步驟 1 的提醒）

# 4) 還原 drop-in：本次新增的 explore-v4-verdict.conf 整檔刪除（不影響同目錄其他 drop-in）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'sudo rm -f /etc/systemd/system/filet-api.service.d/explore-v4-verdict.conf
   sudo systemctl daemon-reload'

# 5) 啟動並確認
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo systemctl start filet-api.service
sudo systemctl status filet-api.service --no-pager
curl -s "http://127.0.0.1:8700/api/public/explore?window=month" \
  | python3 -c "import json,sys;d=json.load(sys.stdin);print(d[\"building\"],d[\"total_scanned\"])"'
# 預期：False 300（快照可用，不是冷建中）；journal 無 Traceback

# 6) follower 確認未受影響（照 Step 1b 同樣的指令，比對 ActiveEnterTimestamp 仍與部署前一致）
systemctl list-units --all 'filet-follower@*' --no-legend | awk '{print $1}' | while read u; do
  echo "=== $u ==="; systemctl show "$u" -p ActiveEnterTimestamp
done
```

回退**不需要動 follower**（步驟中沒有任何一行碰 `filet-follower@*`）。舊程式碼讀
v4 schema 的 DB 本來就無效——所以先還原 DB 到 v3 複本，再回退程式碼，順序不能反：
若先回退程式碼、DB 還停在 v4，舊版 `ExploreStore` 會因為多出的欄位／表結構而讀出
不被舊判準理解的資料（雖然 SQLite 對多餘欄位寬容不會直接炸，但 `evidence_unknown`／
`left_boundary` 等新欄位在舊程式碼裡沒有任何讀取邏輯，等於整批地址的核驗結果被
舊版忽略——這正是 §9.3「回滾不會回滾資料」那節警告的情境）。

#### Step 8：`fills_in_window` 語義備忘（觀測用，非判準）

自本次起 `fills_in_window` 是**上界**（分頁游標重疊未去重，實測高估約 3.7%——
28,000 raw vs 26,976 unique，見 plan「根因 1」附帶缺陷），不是精確筆數；它已不是
任何覆蓋判準的輸入（`grep -rn fills_in_window src/spark/publicapi/hl_explore.py
src/spark/publicapi/explore_publisher.py` 應無命中），僅供觀測與 Task 5 的成交速率
估算——估高會讓週期估短、抓得更密，方向對安全性是保守的。

#### 探測成本模型備忘（Task 11 之後）

- `earlier_fills_seen`（探測窗有成交）：單調、終局，每地址一生一次。
- `no_earlier_activity`（探測窗回空且帳戶首次活動明顯晚於窗口起點）：**窗口綁定**——年齡不滿一個
  掃描窗（30 天）且仍 `partial` 的帳戶，每次 `partial_rescan` 由新 scan 的探測前置多付 **1 頁**探測，
  滿 30 天取得 `earlier_fills_seen` 後終局；`complete` 地址不 rescan、不受影響。
- 獨立探測（輔助份額）只服務**沒有 scan 在跑**的地址（排他規則）；有 scan 在跑者由該 scan 獨占證據寫入。
  部署後若 `probes_executed` 的增速遠高於「待探測地址數＋每日 rescan 數」的量級，優先懷疑這條排他失效。

#### 取樣器與 v4 的相容性（部署前已查，2026-09-22）

`/home/ubuntu/explore-obs/sample.py`（正式機 cron，每 15 分鐘，不在 repo）只讀 v4 仍存在的
欄位（`completeness`／`reason`／`evidence_unknown`／`coverage_gap`／`pages_done` 等），
reason 以字串分組，新的 reason 值只會成為新組別；`external_complete` 的算式
（`complete AND evidence_unknown=0 AND coverage_gap=0`）與 `external_coverage_state` 仍一致。
**不需要改取樣器**。部署後仍請看一眼 `cron.err` 是否仍為 0 bytes。

### 5.8g ⭐⭐⭐ 第九次部署程序（schema v5、全史探測窗、遍歷即時排程；**跟單中，加倍小心**）

<!-- 2026-09-23: explore 探測窗全史化、遍歷排程即時化、v3 游標正規化。plan
docs/superpowers/plans/2026-09-23-explore-probe-window-scan-cadence.md Task 5。
commit 範圍 bbd7adf（第八次已部署版本）..HEAD（Task 1／1b／2／3；Task 4 只加測試）。 -->

> 🛑 **正式機上已有真實用戶正在跟單。** 本節沿用 §5.8f 的第一約束：只重啟 `filet-api`，
> `filet-follower@*` 與四個 timer 不動；任何一步觀察到 follower 異常或 429，**立即回退**，
> 不等觀測期結束、不猶豫。**Step 1b 的 follower 兩個 unit `ActiveEnterTimestamp` 部署前後
> 必須完全相同**——這是每一步都要背在身上的驗收，不是只在 Step 4 查一次。

**這次動了什麼**：`filet-api` 啟動時會把 `/var/lib/filet-api/explore.db` 從 schema v4
自動遷移到 v5（`ExploreStore._migrate_v4_to_v5`，原子＋冪等，見 plan D-M／D-N）：池內
`truncation_suspected`（~122 個）重設為 `unknown` 讓新探測窗重跑、v3 遺留的 95 個游標
正規化到 `window_end_ms` 並就地重算、running scan 殘留的未來 `fills_scan` job 拉到遷移
當下——`fills` 原始成交與非目標游標一筆不動。另外兩處排程／查詢邏輯改動（非遷移，程式
啟動即生效，不需要既有資料配合）：左界探測窗從 `[ws−1d, ws)` 改為全史 `[0, ws)`（D-K，
低頻帳戶不再被 1 天窗誤判疑似截斷）；`fills_scan` 首次到期與 `resume_running` 一律以
MIN 語義拉到 `now`（D-O，遍歷節奏是逐頁，不套增量週期的分散）。`EXPLORE_INDEX_VERSION`
本次維持不變，但覆蓋結論變動（`truncation_suspected` 大幅下降）仍會讓現有快照的
`fills_coverage` 大量過期，適用 §5.8c／§5.8f 的「重啟前預熱」程序。

#### Step 1：部署前基線（沿用 §5.8f Step 1，備份檔名改 v5，全部輸出留存）

```bash
# 1a) 有沒有任何 unit 已經是 failed
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'sudo systemctl --failed --no-pager'
# 預期：0 loaded units listed

# 1b) follower 存活與每個 instance 的啟動時間（部署後要逐一比對，時間戳必須相同）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
  systemctl list-units --all "filet-follower@*" --no-legend | awk "{print \$1}" | while read u; do
    echo "=== $u ==="
    systemctl is-active "$u"
    systemctl show "$u" -p ActiveEnterTimestamp
  done'
# 記下每個 unit 的 ActiveEnterTimestamp——部署後（Step 4）必須逐一相同

# 1c) follower 最近一次成功對帳的時間
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo journalctl -u 'filet-follower@*' --since '2 hours ago' --no-pager | grep -i '對帳\|reconcile' | tail -5"

# 1d) 觀測取樣器最後一筆
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'tail -1 /home/ubuntu/explore-obs/samples.jsonl | python3 -m json.tool' \
  | tee /tmp/pre-v5-sample.json
# 記下 .public（coverage_counts 等）、.scan（遍歷軌進度）、.overdue_by_kind 三段

# 1e) DB 備份（sqlite backup API，不要直接 cp）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo python3 - <<PY
import sqlite3
src = sqlite3.connect("file:/var/lib/filet-api/explore.db?mode=ro", uri=True)
dst = sqlite3.connect("/var/lib/filet-api/explore.db.pre-v5.bak")
src.backup(dst); dst.close()
PY
sudo chown filet-api:filet-api /var/lib/filet-api/explore.db.pre-v5.bak
sudo chmod 600 /var/lib/filet-api/explore.db.pre-v5.bak'
# 驗收：檔案存在且非空
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  'ls -l /var/lib/filet-api/explore.db.pre-v5.bak'

# 1f) 池內 truncation_suspected 與 unknown 的部署前基線（Step 5／Step 6(a)(b) 要用來對照）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo python3 -c \"import sqlite3; c=sqlite3.connect('file:/var/lib/filet-api/explore.db?mode=ro', uri=True); print(c.execute(\\\"select left_boundary, count(*) from fills_sync f join candidate cd on cd.address=f.address and cd.active=1 group by 1\\\").fetchall())\""
# 記下 truncation_suspected 與 unknown 的數字（plan 唯讀查證基線：122／約 34，正式機實際數字以此刻為準）

# 1g) fills 總筆數（Step 5 要求遷移前後不得減少）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo python3 -c \"import sqlite3; c=sqlite3.connect('file:/var/lib/filet-api/explore.db?mode=ro', uri=True); print(c.execute('select count(*) from fills').fetchone())\""

# 1h) 現有 drop-in 的 FILET_EXPLORE_* 現值（本次唯一會動的是 explore-v4-verdict.conf 的 _UNTIL）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "systemctl show filet-api -p Environment --value | tr ' ' '\n' | grep FILET_EXPLORE_"
```

#### Step 2：快照預熱（§5.8c 原則，來源沿用 §5.8f 的實際做法——不是本機冷建）

本次覆蓋結論變動幅度（`truncation_suspected` 122 → 0）足以讓現有快照的 `fills_coverage`
大量過期，適用「先預熱再重啟」。沿用 §5.8f 引言記下的實際做法：**把剛做好的
`explore.db.pre-v5.bak` 拉到本機、用新程式開啟（開啟時自動遷移到 v5）、讓
publisher 第一個 tick 合成快照**——不是 §5.8c 對主網從零冷建（新架構下要數小時且
覆蓋率更差）。

```bash
# 把 Step 1e 的備份拉到本機
mkdir -p /Users/jim/projects/spark/var/localdemo-v5/state /Users/jim/projects/spark/var/localdemo-v5/exchange
scp -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER:/var/lib/filet-api/explore.db.pre-v5.bak \
  /Users/jim/projects/spark/var/localdemo-v5/explore.db
rm -f /Users/jim/projects/spark/var/localdemo-v5/explore_index.json   # 舊版快照忽略，先刪避免混淆

# 本機用「本次要部署的 commit」（含 Task 1–3）對這份 DB 起一個本機 filet-api：
# 開啟時觸發 v4→v5 自動遷移，EXPLORE_UPSTREAM_REFRESH=1 讓 scheduler／publisher 接上，
# HL 呼叫走本機 IP（多數證據已在 DB 內，第一個 tick 幾乎不需要新呼叫就能合成）。
R=/Users/jim/projects/spark/var/localdemo-v5
FILET_API_NETWORK=mainnet FILET_BUILDER_ADDR=<builder 位址> \
FILET_SIWE_DOMAIN=localhost FILET_SIWE_URI=http://localhost:3000 \
FILET_API_DB=$R/api.db FILET_KEYSVC_SOCK=$R/keysvc.sock FILET_PENDING_PATH=$R/pending.json \
FILET_EXCHANGE_DIR=$R/exchange FILET_STATE_BASE=$R/state FILET_LEADERS_PATH=$R/leaders.json \
FILET_FOLLOWERS_PATH=$R/followers.json FILET_ACCRUED_HISTORY_PATH=$R/accrued_history.jsonl \
FILET_EXPLORE_CACHE_PATH=$R/explore_index.json FILET_EXPLORE_DB=$R/explore.db \
EXPLORE_UPSTREAM_REFRESH=1 FILET_API_PORT=8700 \
uv run python -m scripts.run_api > $R/api.log 2>&1 &

# 等 publisher 第一個 tick（min_interval_s 預設 60s；給到 90s 保守值）
sleep 90
grep "schema v4→v5 遷移完成" $R/api.log   # 驗收：本機也印出遷移報告，數字應與 Step 1f/1g 對得上
python3 -c "import json;d=json.load(open('$R/explore_index.json'));print(d['version'],len(d['rows']),d['total_scanned'])"
# 預期：version 與正式機 EXPLORE_INDEX_VERSION 相同、rows/total_scanned 接近 300
kill $(lsof -ti :8700 -sTCP:LISTEN)   # 建完就關

# 推到正式機（在「§3.2 rsync 完成、尚未重啟 filet-api」的時間點做）
scp -i <金鑰路徑> $R/explore_index.json ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER:/tmp/explore_index_new.json
```

#### Step 3：env 變動——本次**沒有新增 env**，只順延既有到期時間

`explore-v4-verdict.conf`（第八次部署已建立）的 `FILET_EXPLORE_SPECIAL_SERVE_RATIO`
（值 `3`）維持不變；本次新增約 122 個探測候選，`FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL`
（原值 `2026-09-24T00:00:00Z`）要順延到**本次部署時刻 +24h**，讓 3:1 輔助份額多撐一天
（逾期由 `ExploreScheduler._special_serve_ratio` 自動 fail-safe 回預設 9，不必人工移除）：

```bash
# 算出「現在 UTC +24h」（macOS date；Linux 版把 -v+24H 換成 -d '+24 hours'）
NEW_UNTIL=$(date -u -v+24H +%Y-%m-%dT%H:%M:%SZ)
echo "$NEW_UNTIL"   # 部署紀錄留底

ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo sed -i 's/^Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL=.*/Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL=${NEW_UNTIL}/' \
     /etc/systemd/system/filet-api.service.d/explore-v4-verdict.conf
   sudo systemctl daemon-reload"

# 驗收：只 grep 這兩個 key（⚠️ 不要印整段 Environment，含 TG token）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo grep 'FILET_EXPLORE_SPECIAL_SERVE_RATIO' /etc/systemd/system/filet-api.service.d/explore-v4-verdict.conf"
# 要到 Step 4 restart 之後，systemctl show 讀到的才是新值（daemon-reload 不會改變已在跑的進程環境）
```

#### Step 4：rsync → stop → 裝快照 → start（沿用 §5.8f 的實際執行順序，不是 §5.8c 的舊順序）

```bash
# a) §3.2 兩段 rsync（本次 pyproject.toml／uv.lock 未變動，已用
#    `git diff --stat bbd7adf..HEAD -- pyproject.toml uv.lock` 確認為空；部署前仍照 §3.2
#    的驗收行 `ls -l uv.lock` 確認 mtime 沒被動到，動到才補跑 uv sync）
#    ……（照 §3.2 全文跑兩段 rsync＋chown，此處不重複）

# b) 停 filet-api（follower 不動）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'sudo systemctl stop filet-api.service'

# c) 裝 Step 2 做好的快照（沿用 §5.8c 的 install 慣例：先備份舊檔再覆蓋）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
  P=$(systemctl show filet-api -p Environment | tr " " "\n" | grep FILET_EXPLORE_CACHE_PATH | cut -d= -f2)
  sudo cp -a "$P" "$P.bak-$(date -u +%Y%m%d)"
  sudo install -o filet-api -g filet-api -m 644 /tmp/explore_index_new.json "$P"
  rm /tmp/explore_index_new.json
  sudo python3 -c "import json;d=json.load(open(\"$P\"));print(\"installed\",d[\"version\"],len(d[\"rows\"]))"'

# d) 起 filet-api（此時才會觸發 DB 的 v4→v5 自動遷移，見 Step 5）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo systemctl start filet-api.service
sudo systemctl status filet-api.service --no-pager'   # 確認 active

# e) 立即比對 follower 未被牽連：與 Step 1b 記下的值逐一比對，必須完全相同
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
systemctl list-units --all "filet-follower@*" --no-legend | awk "{print \$1}" | while read u; do
  echo "=== $u ==="; systemctl show "$u" -p ActiveEnterTimestamp
done'
```

不符（任何一個 follower 的 `ActiveEnterTimestamp` 變了）→ **立即回退**（Step 7），
不要先排查——理由同 §5.8f：一旦動到 follower 代表對「重啟範圍」的假設本身錯了，
優先保用戶資金安全。

#### Step 5：遷移報告核對

啟動日誌會印一行（`explore_store.py:1046`，`logger.warning`，會進 journald）：

```bash
sudo journalctl -u filet-api --since '5 min ago' --no-pager \
  | grep "schema v4→v5 遷移完成"
```

預期格式：`explore store: schema v4→v5 遷移完成（D-M／D-N 工作量報告）：{'before': {...},
'after': {...}, 'work': {'probes_needed': N, 'cursors_normalized': N,
'verdicts_recomputed': N, 'scan_jobs_advanced': N}}`。主線程在 2026-09-23 02:32 UTC
正式機複本上的獨立重現基準（**同量級即可，不要求逐字相等**——正式機這段時間仍有新候選
進出與既有遍歷推進）：

```
probes_needed 156、cursors_normalized 164、verdicts_recomputed 172、scan_jobs_advanced 25
池內 truncation_suspected 122 → 0、complete 128 → 139
```

**判讀**：`after` 的池內 `truncation_suspected` 必須為 **0**（D-M 的重設對象是池內 active
地址全集）；`work.probes_needed` 應與 Step 1f 記下的 `truncation_suspected + unknown`
同量級；整行沒出現、或 `truncation_suspected` 遷移後仍非 0 → **立即回退**。

另外核對 `fills` 筆數（同 Step 1g 的查詢）：遷移前後必須**相同**（遷移不刪 `fills`）；
減少 → 立即回退。抽查 2–3 個非目標游標（`pages_done>0` 或差距 `>1d` 的 scan）在遷移前後
`cursor_ms` 一字不動（D-N 反向護欄，同款查詢見 plan Task 3 測試 `test_migrate_v4_to_v5_does_not_touch_other_cursors`）。

#### Step 6：部署後觀測門檻（至少涵蓋一個完整 24 小時重排週期）

沿用 §5.8f 的觀測表（follower 存活／429／Traceback／explore 父 scope 全域權重／探測進度／
`fills` 類 overdue／對外 complete 曲線／base 逾期／高頻非熱門位址數），**加三列**（本次
D-K／D-O／Task 1b 專屬）：

| 指標 | 來源 | 門檻 | 不達標的動作 |
|---|---|---|---|
| 池內 `truncation_suspected` 收斂 | DB：`select count(*) from fills_sync s join candidate cd on cd.address=s.address and cd.active=1 where s.left_boundary='truncation_suspected'` | 6 小時內降到個位數（D-M 重設後由全史探測窗重新判定，遷移當下基線 0，若又回升代表新判定有問題） | 查 `_run_probe` 的全史窗實作是否真的生效（Task 2 測試 `test_probe_queries_full_history_before_window_start`）；不要調寬 D-L 的模糊帶 |
| 池內 `left_boundary='unknown'` 單調下降 | 同上查詢改 `left_boundary='unknown'` | 遷移後基線約 156（Step 5 的 `probes_needed`），2 小時內至少 −20 | 查獨立探測（輔助份額）是否真的排到這批地址（`_PROBE_CANDIDATE_WHERE`，同 §5.8f 「探測進度」列的排查方式） |
| 遍歷軌不停擺 | `samples.jsonl` 的 `scan.scan_pages_15m`；DB：`select count(*) from refresh_job where kind='fills_scan' and next_attempt_at<=strftime('%s','now')` | `scan_pages_15m` 不得連續 4 筆（1 小時）為 0，且同時存在到期的 `fills_scan` job（Task 1／1b 修的正是這個：到期改 `now`、`resume_running` 用 MIN 語義拉近） | 查 Task 1b／3c 的對帳計數（`reconciled.resume_running_created`／`resume_running_pulled_forward`；Task 3c 起「既有且未變」不計，穩態每輪應接近 0）；本表沿用的舊版「頁面占比」門檻已在 §5.8f 移除，不要重新引用 |
| 隔離不得被對帳拆掉（Task 3c C1） | DB：`select count(*) from refresh_job where kind='fills_scan' and last_error is not null`（隔離／退避中的 job 數）與其 `next_attempt_at` 是否維持在未來；`/api/ops/health` 的 `explore_refresh.quarantined_max_attempts`（admin session） | 隔離中 job 的 `next_attempt_at` 在下一輪對帳（30 分鐘）後**不變**；`quarantined_max_attempts` 24h 內停在固定值、不持續遞增 | 持續遞增＝C1 回歸未封死 → Step 7-pre 先停背景工作，回報主線程 |

> 「至少一個完整 24 小時重排週期」的理由與 §5.8f 相同：`FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL`
> 已順延到本次部署時刻 +24h（Step 3），24 小時觀測窗要涵蓋「加速期」與「到期自動回 9:1
> 後」兩種狀態，才能確認到期自動恢復真的生效。

#### Step 7-pre：先試「只停背景工作」——比整體回退更輕的第一道階梯

與 §5.8f Step 7-pre 完全相同（`EXPLORE_UPSTREAM_REFRESH` 改 0、`daemon-reload`、
`restart filet-api`，不還原 DB）；步驟與驗收指令照抄 §5.8f 該節，此處不重複。

#### Step 7：回退（獨立成立，不需要回頭讀其他段）

任何一項達到「立即回退」門檻，或觀測期內出現任何未預期的 follower 異常：

```bash
# 1) 停 filet-api（follower 不動）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'sudo systemctl stop filet-api.service'

# 2) 還原 DB（用 Step 1e 的 pre-v5.bak；WAL 檔一併清掉）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo rm -f /var/lib/filet-api/explore.db-wal /var/lib/filet-api/explore.db-shm
sudo install -o filet-api -g filet-api -m 600 \
  /var/lib/filet-api/explore.db.pre-v5.bak /var/lib/filet-api/explore.db'

# 3) 還原上一版程式碼（本機驅動，§9.3 標準模型）
cd /Users/jim/projects/spark
git status --porcelain            # 必須是空的
git checkout bbd7adf              # bbd7adf = 本次修法之前、上一次已部署的版本（第八次部署）
git describe --always --dirty     # 驗收：印出的就是即將回退部署的版本
# 回 §3.2 從頭整節跑一遍，完成後 git checkout 回原本的開發分支

# 4) 還原 drop-in：explore-v4-verdict.conf 第八次部署就已存在，本次只改了 _UNTIL 的值，
#    回退是把該值改回原值，不是刪檔（刪檔會連第八次的 SPECIAL_SERVE_RATIO=3 一起撤掉，
#    但第八次仍在其原訂到期時間內合法生效）：
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER \
  "sudo sed -i 's/^Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL=.*/Environment=FILET_EXPLORE_SPECIAL_SERVE_RATIO_UNTIL=2026-09-24T00:00:00Z/' \
     /etc/systemd/system/filet-api.service.d/explore-v4-verdict.conf
   sudo systemctl daemon-reload"

# 5) 啟動並確認
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo systemctl start filet-api.service
sudo systemctl status filet-api.service --no-pager
curl -s "http://127.0.0.1:8700/api/public/explore?window=month" \
  | python3 -c "import json,sys;d=json.load(sys.stdin);print(d[\"building\"],d[\"total_scanned\"])"'
# 預期：False 300；journal 無 Traceback

# 6) follower 確認未受影響（照 Step 1b 同樣的指令，比對 ActiveEnterTimestamp 仍與部署前一致）
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
systemctl list-units --all "filet-follower@*" --no-legend | awk "{print \$1}" | while read u; do
  echo "=== $u ==="; systemctl show "$u" -p ActiveEnterTimestamp
done'
```

回退**不需要動 follower**。順序不能反（先還原 DB、再回退程式碼）——理由與 §5.8f Step 7
相同：舊版 `ExploreStore` 讀 v5 schema 的 DB 會因為新欄位／新語義而整批地址核驗結果失真，
見 §9.3「回滾不會回滾資料」。

#### 預期效果（部署後，引自 plan「預期效果」表）

| 時點 | 預期 |
|---|---|
| +1h | 遷移當下池內 `truncation_suspected` 已為 0（D-M 重設）；**`unknown` 從 ~156 開始下降**（每小時約 12–15 個，輔助份額 3:1），對應的 complete 同步上升 |
| +2–3h | 35 個 `backfilling` 全部開跑並多數完成 |
| +6–8h | 池內 complete 121 → ~250；剩下為證據真的不足（全史窗仍空且帳戶更老）或 `unresolved_gap` |
| +24h | 觀測結束；第二份 24h 日誌 |

### 5.8h 主機資源取樣（CPU／RAM，2026-09-23 起常駐；使用者要求）

正式機是 Lightsail 2 vCPU／1.9 GB，沒裝 sysstat，分鐘級歷史只有主控台 Metrics。為了回答
「跟單者變多要不要升級」，`ubuntu` crontab 另有一條（與 §5.8e 的 `sample.py` 錯開，:02/:17/:32/:47）：

```
2,17,32,47 * * * * /usr/bin/python3 /home/ubuntu/explore-obs/host_sample.py >/dev/null 2>>/home/ubuntu/explore-obs/host_cron.err
```

`host_sample.py`（純 python3、不 sudo、不碰任何 service）每次追加一行 JSON 到 `explore-obs/host.jsonl`：
`load`、`cpu_pct_since_prev`／`steal_pct_since_prev`（/proc/stat 對上次樣本差分，狀態在 `host_state.json`）、
`mem_mb{total,available,used,swap_used}`、`psi{cpu,memory}`、`follower_count`、`services{filet-api, filet-follower@*}` 的
MemoryCurrent／CPU 秒／restarts、`disk_used_pct`、`top_rss`。

看趨勢（唯讀）：

```bash
tail -96 /home/ubuntu/explore-obs/host.jsonl | python3 -c '
import sys,json
for l in sys.stdin:
    d=json.loads(l); m=d["mem_mb"]
    print(d["t"][5:16], "cpu%%=%s"%d["cpu_pct_since_prev"], "load=%s"%d["load"][0], "avail=%sMB swap=%sMB"%(m["available"],m["swap_used"]), "followers=%s"%d["follower_count"], "api=%sMB"%d["services"]["filet-api"]["mem_mb"])'
wc -c /home/ubuntu/explore-obs/host_cron.err   # 應為 0
```

基線（2026-09-23 13:27 UTC，2 follower）：available ~1,047 MB、swap 300 MB、api cgroup 934 MB（RSS 384、峰 605、其餘是 explore.db 頁快取）、
follower 各 ~40 MB／≈0.2% CPU、整機 CPU 均值 ≈12%、steal 0.3%。**升級到 4 GB 的門檻**（任一）：follower ≥ 8–10、
`available` 持續 < 400 MB、`swap_used` > 800 MB、PSI memory `full_avg300` > 0 持續出現。升級＝換 Lightsail 方案並重開機，
要挑 follower 無部位（或先 owner_close）的時段。

### 5.8i ⭐⭐ 單檔熱修程序（2026-09-29 PUMP `invalid price` 事故；**跟單中、只改一個 .py 檔時用**）

事故：follower `f438b3…` 跟 leader 的 PUMP 減倉單反覆被拒 `Order has invalid price`。根因是
`src/spark/exchange/hyperliquid.py` 的 `_round_px` 只做 5 位有效數字、漏了 HL「小數位 ≤ 6 − szDecimals」
這條規則（PUMP szDecimals=0，`mid×0.95 = 0.0045144` 是 7 位小數）。開倉走 SDK `market_open`（SDK 自己捨入
正確）所以只有平倉／kill switch／panic／鏡射掛單這些 adapter 自算價的路徑會中。修法 commit `5563ddd`，
plan `docs/superpowers/plans/2026-09-29-px-rounding-sz-decimals.md`。

**為什麼不走 §3.2 整包 rsync**：本機工作樹當時有另一條線的未 commit web 改動，整包 rsync 會把它推上去。
只改一個 Python 檔時，單檔熱修在**兩個前提都成立**時與整包部署等價：

```bash
# 前提 1：正式機 DEPLOYED_VERSION 的 commit == 本機修法前的 HEAD
cat /opt/filet/spark/DEPLOYED_VERSION            # 在正式機
git rev-parse HEAD~1                             # 在本機（修法 commit 的父）
# 前提 2：正式機上該檔與那個 commit 的版本逐位元一致（空輸出＝一致）
git show HEAD~1:src/spark/exchange/hyperliquid.py | ssh -i <金鑰> ubuntu@<IP> \
  'diff /opt/filet/spark/src/spark/exchange/hyperliquid.py -'
```

任一前提不成立 → 回 §3.2 整包部署，不要熱修（會做出一棵 git 裡不存在的樹）。

```bash
# 本機：上傳 commit 版（不是工作樹版）
git show HEAD:src/spark/exchange/hyperliquid.py > /tmp/hl.py && scp -i <金鑰> /tmp/hl.py ubuntu@<IP>:/tmp/hyperliquid.py
# 正式機：備份 → 安裝 root:root 644 → 驗證 → 用正式機的 Python 驗算修法 → 滾動重啟 follower
T=/opt/filet/spark/src/spark/exchange/hyperliquid.py
sudo cp $T /tmp/hyperliquid.py.bak-$(date +%Y%m%d) && sudo chmod 600 /tmp/hyperliquid.py.bak-*
sudo install -o root -g root -m 644 /tmp/hyperliquid.py $T && diff -q /tmp/hyperliquid.py $T && rm /tmp/hyperliquid.py
cd /opt/filet/spark && sudo -u filet-engine .venv/bin/python -c "from spark.exchange.hyperliquid import HyperliquidAdapter"
/opt/filet/spark/deploy/reload_follower.sh        # follower 清單動態取，不寫死
systemctl list-units "filet-follower@*" --no-pager
sudo journalctl -u "filet-follower@*" --since "2 minutes ago" --no-pager -o cat | grep -iE "traceback|error"
```

之後照 §3.2 末尾寫 `DEPLOYED_VERSION`，**多加一行** `note=hotfix single-file <路徑> over <前一版 commit>`，
讓下一個人知道正式機是「前一版整包＋這一個檔」而不是整包新版（tests／docs 沒推上去，對 runtime 無差）。
回滾＝把 `/tmp/hyperliquid.py.bak-*` 裝回去再跑 `reload_follower.sh`。

驗收：部署後只在 leader 下一次減倉才有端到端證據（follower 送 reduce-only IOC 且成交）；TG 不再出現
`平倉失敗 … invalid price`。**journal 沒有 info 級日誌**（repo 無 `basicConfig`），要看 HL `userFillsByTime`。

### 5.8j ⭐⭐ settle 驗證重複成交修法（2026-09-30／10-01；**兩檔熱修，跟單中**）——**已於 2026-10-03 00:52Z 部署**

部署記錄（2026-10-03）：前提 2 兩檔皆與 `87472d7` 逐位元一致；正式機 src 樹等同 `87472d7`（前一標記 `411c6b4` 是
filet 兩檔熱修 over `c4632ac`，c4632ac..87472d7 的 src 只動那兩檔）。備份 `/tmp/{executor,orders}.py.bak-20261003`（root 600）；
`install` 後 import 驗算通過；`reload_follower.sh` 滾動重啟三個 follower（f438b3／f6b3e7／fb8c35），NRestarts=0；
一個週期後 journal 無 traceback／error／critical；`/var/lib/filet-exchange/engine/health/<id>.json` 三個都在重啟後
重新寫入（00:55:02Z，`last_cycle=no_action`）。`DEPLOYED_VERSION` = `3994e35`，note 記錄熱修鏈。
回滾：兩個備份裝回 `src/spark/copytrade/` 再跑 `reload_follower.sh`。

事故：follower `f438b3…` 09-29 PUMP、09-30 ENA 各一則 CRIT「掛單重試後仍不符：缺少 1、多餘 0」。根因是
`_reconcile_orders` 的 settle 驗證把「鏡射掛單已在 2 秒內成交」當成「沒下成」而重下同一張單，重下的單立刻以 taker
成交＝重複執行（違反工程原則 #2：非冪等寫入不得盲重試）。指紋：`userFillsByTime` 同價同量兩張相隔約 2.7 秒，
第一張 `crossed=False`、第二張 `crossed=True`；`historicalOrders` 兩張都顯示 filled，單看它會被誤導。
修法 commits `2c5e591`（D1–D3）、`2fe572b`（F1–F3：部分成交殘單、1:1 配對、失敗預算）、`36ba9b7`（C15：touched_oids 收斂），
plan `docs/superpowers/plans/2026-09-30-settle-retry-no-duplicate-fill.md`、`2026-10-01-settle-residual-and-1to1.md`。
四輪 opus fresh 審查＋變異測試（每個保護條件都有測試會轉紅）＋Fable 第二意見複核。

**部署範圍只有兩個檔**：`src/spark/copytrade/executor.py`、`src/spark/copytrade/orders.py`。照 §5.8i 單檔熱修程序，
差別：前提 1 的「修法前 HEAD」是 `87472d7`（三個修法 commit 的父）；前提 2 與 scp／install／備份對**兩個檔各做一次**；
import 驗算改 `from spark.copytrade.orders import _reconcile_orders`；`DEPLOYED_VERSION` 的 note 寫
`hotfix two-file copytrade/{executor,orders}.py over 87472d7`。任一前提不成立 → §3.2 整包。

**部署後 operator 會看到的行為改變**：
1. CRIT「掛單重試後仍不符：缺少 N」只在**真正下單失敗兩次**時出現，必附「補單失敗：…拒因」；鏡射單成交不再誤發。
2. 「診斷：… reduce-only 掛單已被交易所修剪 …」這行**不再存在**（函式已刪）。部分成交殘單與 7/28 那類修剪形狀改為
   靜默保留、下一輪（60 秒）依 leader 最新狀態重算——不是故障。
3. 「多餘 N」只列真正形狀不符（價格不同、量比目標大、原量對不上）或撤不掉的單。
4. shadow／ActionRecord 的 place payload 多了 `status`（resting／filled／unknown／rejected）與 `filled_sz`。

驗收：部署後一週內 `userFillsByTime` 不再出現上述 2.7 秒指紋；TG 不再出現「缺少 N、多餘 0、原因未能自動判定」。
回滾＝兩個 `/tmp/*.py.bak-*` 裝回去再跑 `reload_follower.sh`。

### 5.8k ⭐⭐⭐ explore.db 清理／VACUUM 維護窗＋purge 接線部署＋TG 告警（2026-10-04；**跟單中、三個 follower**）

<!-- 2026-10-04: plan docs/superpowers/plans/2026-10-04-explore-db-purge-vacuum-alerting.md。
背景：explore.db 從 09-23 的 1.0 GB 長到 2.26 GB（`ExploreStore.purge()` 寫好但從未被呼叫），
DB 大於 page cache 後發布器每分鐘的 get_fills() 全打磁碟，PSI io full 80%+，11:26 UTC 開始
nginx 502/504。11:33 UTC 以 §5.8f Step 7-pre（EXPLORE_UPSTREAM_REFRESH=0）止血。 -->

> 🛑 三個 `filet-follower@*` 全程不動。本節唯一會停的是 `filet-api`（維護窗 10–20 分鐘，期間網站 502）。
> follower 清單**動態取**：`systemctl list-units --all "filet-follower@*" --no-legend --plain`，不要寫死。

#### Step 0：目前狀態（止血中）

`EXPLORE_UPSTREAM_REFRESH=0`（drop-in `explore-refresh.conf`，原檔備份 `/tmp/explore-refresh.conf.bak-202610041133`）：
探索榜停在最後一份快照，API 正常。**不要在維護窗之前把它改回 1**——改回去 IO 會立刻再飽和。

#### Step 1：基線（唯讀）

```bash
ssh -i <金鑰> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
for u in $(systemctl list-units --all "filet-follower@*" --no-legend --plain | awk "{print \$1}"); do echo "$u $(systemctl show $u -p ActiveEnterTimestamp --value)"; done | tee /tmp/fol_before.txt
sudo systemctl --failed --no-pager | tail -1
ls -la /var/lib/filet-api/ | grep explore.db; df -h / | tail -1
cat /proc/pressure/io | head -2
tail -1 /home/ubuntu/explore-obs/host.jsonl | python3 -c "import sys,json; d=json.load(sys.stdin); print(d[\"t\"], d[\"mem_mb\"], d.get(\"psi_io\"), d.get(\"nginx_499_15m\"), d.get(\"explore_db_mb\"))"'
```

#### Step 2：清舊備份、停 api、建 pre-purge 備份

```bash
ssh -i <金鑰> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo rm -f /var/lib/filet-api/explore.db.pre-75.bak /var/lib/filet-api/explore.db.pre-78.bak \
           /var/lib/filet-api/explore.db.pre-79.bak /var/lib/filet-api/explore.db.pre-v4.bak \
           /var/lib/filet-api/explore.db.pre-v4.bak-shm /var/lib/filet-api/explore.db.pre-v4.bak-wal
sudo systemctl stop filet-api.service; systemctl is-active filet-api || true
sudo python3 - <<PY
import sqlite3
src = sqlite3.connect("file:/var/lib/filet-api/explore.db?mode=ro", uri=True)
dst = sqlite3.connect("/var/lib/filet-api/explore.db.pre-purge.bak")
src.backup(dst); dst.close(); print("backup ok")
PY
sudo chown filet-api:filet-api /var/lib/filet-api/explore.db.pre-purge.bak; sudo chmod 600 /var/lib/filet-api/explore.db.pre-purge.bak
ls -l /var/lib/filet-api/explore.db.pre-purge.bak'
```

（api 停著時 2.26 GB 的 backup 約 1–2 分鐘；`pre-v5.bak` 先留著，維護窗驗收一週後再刪。）

#### Step 3：離線 purge（無上界）＋ VACUUM

先把 `deploy/ops/explore_offline_maintenance.py` 隨 §3.2 rsync 推上去（它只依賴已部署的 `src/`），或單檔 scp 到 `/tmp/`：

```bash
ssh -i <金鑰> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo -u filet-api /opt/filet/spark/.venv/bin/python /opt/filet/spark/deploy/ops/explore_offline_maintenance.py \
  --db /var/lib/filet-api/explore.db --purge --vacuum 2>&1 | tee /tmp/explore-maint-$(date -u +%Y%m%d%H%M).log'
```

腳本會：拒絕在 `filet-api` active 時執行 → 印 before 計數 → `purge(now)`（退池 >7 天位址連帶 fills／scan／sync／cache、
fills 只留 35 天、done scan 留 30 天）→ `wal_checkpoint(TRUNCATE)` → `auto_vacuum=INCREMENTAL` → `VACUUM` →
`integrity_check` → 印 after 計數與檔案大小。**判讀**：`integrity: ok` 且 after 的 `candidate_stale_no_job == 0`；
預期 `candidate` ≈ 344、fills 數十萬～百萬、檔案 2.26 GB → 1.0–1.3 GB。`integrity` 非 ok → **不要 start**，
`install -o filet-api -g filet-api -m 600 explore.db.pre-purge.bak explore.db`（清 -wal/-shm）後回退。

#### Step 4：部署 purge 接線程式碼、開回刷新、start

> ⚠️ **從乾淨的 worktree 推，不要從工作樹推**（2026-10-04 發現）：同一台 Mac 可能有另一個 session 正在改
> `app.py`／`web/`（未 commit），§3.2 的 rsync 是推整棵工作樹，會把別人做到一半的東西帶上正式機。
> `git worktree add /tmp/spark-deploy <commit> && rsync … /tmp/spark-deploy/ …`，推完 `git worktree remove /tmp/spark-deploy`。
> `DEPLOYED_VERSION` 的 commit 也要用那個 `<commit>`（`git -C /tmp/spark-deploy rev-parse HEAD`）。

```bash
# 本機：§3.2 兩段 rsync（exclude 清單照抄；來源改為乾淨 worktree）＋ chown 排除 var/；pyproject 未變則跳過 uv sync
# 正式機：
ssh -i <金鑰> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER '
sudo sed -i "s/^Environment=EXPLORE_UPSTREAM_REFRESH=.*/Environment=EXPLORE_UPSTREAM_REFRESH=1/" /etc/systemd/system/filet-api.service.d/explore-refresh.conf
sudo systemctl daemon-reload
sudo systemctl start filet-api.service
for i in $(seq 1 60); do curl -s -m 3 -o /dev/null http://127.0.0.1:8700/api/public/status && { echo "api up ${i}s"; break; }; sleep 1; done
sudo cat /proc/$(systemctl show filet-api -p MainPID --value)/environ | tr "\0" "\n" | grep -E "EXPLORE_UPSTREAM_REFRESH|FILET_EXPLORE_PURGE"
for u in $(systemctl list-units --all "filet-follower@*" --no-legend --plain | awk "{print \$1}"); do echo "$u $(systemctl show $u -p ActiveEnterTimestamp --value)"; done | diff /tmp/fol_before.txt - && echo "followers unchanged"
sudo systemctl --failed --no-pager | tail -1'
# 寫 DEPLOYED_VERSION（§3.2 末段）
```

驗收（部署後 1 小時內）：`/proc/pressure/io` some avg300 < 30%；`host.jsonl` 的 `nginx_499_15m` 回到個位數、`nginx_5xx_15m` 0；
公開站 `/`、`/api/public/status` < 0.5 s；30 分內 journal 出現 `explore scheduler: purge 本輪刪除 {...}`（全 0 也正常）。
`/api/ops/health.explore_refresh` 多了 `purged`／`purge_errors`／`purge_enabled`。

#### Step 5：回退

- purge 接線有問題 → drop-in 加 `Environment=FILET_EXPLORE_PURGE=0`、daemon-reload、`restart filet-api`（資料面不可逆，
  但 `pre-purge.bak` 是 purge 前的完整快照）。
- IO 又飽和 → Step 7-pre（`EXPLORE_UPSTREAM_REFRESH=0` ＋ restart），網站先活、榜單凍結。

#### Step 6：TG 告警 cron（root）

`deploy/ops/filet_alert.py` scp 到 `/home/ubuntu/explore-obs/filet_alert.py`；token／chat id 由腳本從 `filet-api` unit env 讀，
不落地。先 `sudo python3 /home/ubuntu/explore-obs/filet_alert.py --dry-run`，再 `--test` 送一則，使用者 TG 收到才裝 cron：

```
# sudo crontab -e
5,20,35,50 * * * * /usr/bin/python3 /home/ubuntu/explore-obs/filet_alert.py >/dev/null 2>>/home/ubuntu/explore-obs/alert_cron.err
```

門檻：available < 400 MB、PSI io some avg300 > 50%、nginx 499/15m > 10、explore.db > 2,500 MB、任一 filet unit／nginx 非 active、
failed unit > 0、取樣器 20 分沒新資料。去重：首次即發、持續每 6 小時提醒、恢復發 recovered。

#### demo 自救卡（2026-10-07 起使用者在國外；任何人都能照做）

1. 開演前 30 分：`ssh … 'cat /proc/pressure/io | head -1; tail -1 /home/ubuntu/explore-obs/host.jsonl | cut -c1-300; for u in filet-api nginx; do systemctl is-active $u; done'`
   ＋ 瀏覽器開 `https://trade.filet.app/` 與 `/explore` 各一次（<1 秒算正常）。
2. 網頁 >3 秒或 502：`sudo systemctl restart filet-api`（4–11 秒，follower 不動）。
3. 還是慢：Step 7-pre（`EXPLORE_UPSTREAM_REFRESH=0` ＋ restart）——榜單凍結但網站全速。
4. **不要**：重開機（kernel 更新待重啟，會動到 follower）、部署任何程式、動 follower。

### 5.8l HFT 過濾器部署與觀測（2026-10-05 plan `docs/superpowers/plans/2026-10-05-explore-hft-filter.md`）

- 部署：§3.2 整包 rsync（從乾淨 worktree）→ `restart filet-api`。schema v5→v6 在啟動時自動遷移
  （只 `ALTER TABLE candidate ADD COLUMN` 四欄，秒級、冪等）；不需要維護窗、不需預熱快照
  （探索列結構未變）。
- 新 env（全部可省略）：`EXPLORE_HFT_MAX_VLM_MONTH_USD`（預設 1e8）、`EXPLORE_HFT_MAX_FILLS_30D`
  （6000）、`EXPLORE_HFT_COOLDOWN_S`（2592000；下限 3600，設更小視同 3600）、`FILET_EXPLORE_CANDIDATE_KEEP_S`（604800）。
  任一 HFT 門檻設 0 ＝ 停用該閘（回退不必回退程式）。
- 觀測：`/api/ops/health` → `explore_refresh.hft`：`flagged_total`／`last_flagged`／
  `vlm_excluded_last_round`（預期 ≈10）／`cooldown_last_round`／`errors`（flag 落地失敗計數，應為 0）。
  ⚠️ 該端點是 `_require_admin`（管理員錢包登入的瀏覽器 session），**ssh 拿不到**（curl 回 `{"detail": …}`）；
  ssh 端用下一條的 DB 查詢＋journal 關鍵字 `判定 HFT`／`flag_hft 失敗` 代替。
- **部署紀錄 2026-10-04 18:50Z**：`964b471`（main，HFT 過濾器 12 commits）。§3.2 兩段 rsync（來源 `/tmp/spark-deploy`
  乾淨 worktree；pyproject md5 未變故略過 `uv sync`；無 web 改動故不 build、不 restart dashboard）→ chown 排除 var/
  （非 root 檔 4＝.venv symlink 例外）→ `restart filet-api`（6 s 回 200）→ schema 自動升 6（`PRAGMA table_info(candidate)`
  末四欄 `hft_*`）→ `DEPLOYED_VERSION` → 三 follower 時間戳不變、`systemctl --failed` 空、`filet_regression_check --http --ssh`
  67/67。部署當下 PSI avg300 74.7%（飽和中）；重啟後 4 分鐘 `flagged=0`（預期：H1 等下一輪 candidates ≤30 分、H2 等各位址
  下一頁）。**19:10:05Z 第一輪 candidates**：H1 的 10 顆（0xb67c…、0xedea…、0xb48e…、0xbf73…、0x30af…、0x6db7…、
  0x98e8…、0x5b5f…、0x50b9…、0x0f2d…）全部 `active=0`、池子補回 300；active 成交列 1,610,475 → 812,556（−49.5%）；
  19:12Z PSI some avg60 0.54%／avg300 5.2%（部署前 74%）。H2 尚未命中任何位址（等各位址下一頁，首日內）。
  ⚠️ 觀測教訓：重啟後 candidates job 逾期 14 分鐘才被領走——不是壞掉，是 claim 與每分鐘發布共用同一執行緒、
  同優先度的 115 個逾期 state job 排在前面；判斷排程器是否活著看 `endpoint_cache.fetched_at`／`refresh_job.created_at`
  的最大值是否在推進，不要看 `lease_until`（完成即釋放，永遠是空的）。
- 查被標記清單（唯讀）：
  `sudo python3 -c "import sqlite3;c=sqlite3.connect('file:/var/lib/filet-api/explore.db?mode=ro',uri=True);print(c.execute('SELECT address,hft_reason,hft_value,datetime(hft_until,\"unixepoch\") FROM candidate WHERE hft_until IS NOT NULL ORDER BY hft_value DESC').fetchall())"`
- 驗收（部署後 24 小時）：`/proc/pressure/io` some avg300 日級分布回到個位數；
  `/proc/$(systemctl show filet-api -p MainPID --value)/io` 的 `read_bytes` 增速 ≪ 8 MB/s；
  `host.jsonl` 的 `nginx_499_15m` 回到個位數；探索榜仍 300 列、`vlm_excluded_last_round` ≈ 10、
  首日 `flagged_total` 約 30–45（既有池內 ≥6,000 筆者會在各自下一次 scan 時被抓）。
- 既有池內已回補完成的位址在下一次增量頁寫入時評估 H2（高頻位址週期 1–6 小時），首日內應全部處理完。

### 5.8m ⭐⭐⭐ 代理授權到期與續簽（2026-12-24，plan `docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`；**跟單中，加倍小心**）——**已於 2026-12-24 13:37–13:45Z 部署 `daa9f74`；到期鎖定期間的 Telegram 訊息（第 8 節）於 2026-12-26 14:30–14:38Z 部署 `dbacc52`**（記錄見附錄 B）

**為什麼有這一節**：2026-12-21 一位客戶（`0x438B…dce9`）的代理授權到期，引擎照常運轉、心跳 `last_cycle: ok`、
告警 0，兩天後 leader 開單沒被鏡射，是客戶自己發現。根因是 HL 的代理授權**會到期**，而舊版引擎不看。
這一節是營運者遇到「授權快到期／已到期／續簽卡住／被自動平倉」時的查表。

#### 1. 名詞（白話）

| 名詞 | 白話 |
|---|---|
| **代理（agent）** | 客戶授權給我們引擎代為下單的「子金鑰」。只能下單，**不能提領或轉帳**。授權寫在鏈上（HL 的 `extraAgents`），**有到期日**。 |
| **預備金鑰** | 續簽時先生成、等客戶簽完才生效的新子金鑰，檔名 `agent.next.key`。客戶還沒簽之前它只是一個檔，沒有任何權限。 |
| **轉正** | 把預備金鑰換成正式金鑰：`agent.next.key` 取代 `agent.key`，舊的留成 `agent.key.retired-<epoch>`。由 API 在**親自查到預備位址已在鏈上**之後才做。 |
| **引擎／follower** | 每位客戶一顆的跟單進程 `filet-follower@<account_id>`。`account_id` ＝ `f` ＋ 客戶地址去掉 `0x`。 |
| **watcher** | `filet-auto-activate`，每分鐘跑一次，負責「新客戶完成 onboarding 後替他啟動引擎」。**與續簽無關**，它不會替任何人續簽。 |
| **kill switch（熔斷鎖）** | 狀態根裡的一個檔 `killswitch.tripped`（俗稱 ARM 檔）。檔存在＝引擎只做收尾、不開新倉。各種原因的鎖靠檔內的 `reason` 區分。 |
| **心跳** | 引擎每輪寫的一份摘要 `/var/lib/filet-exchange/engine/health/<account_id>.json`（API 讀它顯示儀表板與 `/api/ops/health`）。 |

#### 2. 鏈上事實（全部是實測，不是文件推論；plan §1）

| # | 事實 | 對營運的意義 |
|---|---|---|
| E1 | 具名代理不帶 `valid_until` → 效期**恰好 90 天** | HL 官網手動簽的授權只有 90 天 |
| E2 | `agentName` 寫成 `"<名> valid_until <epoch 毫秒>"` 可指定到期；鏈上 `name` 只留 `<名>` | 我們簽的授權一律帶 `valid_until` |
| E3 | `valid_until` 超過「現在＋180 天」→ 被拒，錯誤字串是誤導性的 `Agent valid_until already expired.` | 我們取 180 天減 1 小時（`approval_valid_until_ms`） |
| E4 | **授權仍有效時，重簽同一把位址（同名或異名）→ 被拒 `Extra agent already used.`** | 到期前不能在 HL 官網「原位址重簽」續簽；必須換新位址（儀表板的「重新授權」做的就是這件事） |
| E5 | 新位址＋**同名** → 接受，舊位址立刻失效，`extraAgents` 只剩新的 | 續簽一定沿用鏈上目前的名字，舊金鑰才會被取代 |
| E6 | 被取代的舊代理送單，錯誤字串兩種：`Must deposit before performing actions. User: 0x…`、`User or API Wallet 0x… does not exist.` | 引擎看到這兩句會立刻重查鏈上（`AGENT_REJECT_PHRASES`） |
| E7 | 取代後立刻再取代一次 → 被拒 `User has pending agent removal`（持續多久**未量測**） | 連續兩次續簽，第二次會被拒，稍後重試 |
| E8 | 掛單不受代理取代影響（掛單屬於帳戶，不屬於代理） | 換金鑰的空檔不會掉掛單 |
| E9 | **到期之後**重簽同一把位址 → 接受（主網 2026-12-23 實測） | 到期後客戶到 HL 官網原位址重簽可以救 |
| E10 | 到期的代理**不再出現**在 `extraAgents`（查不到到期日） | 「清單裡沒有」＝已到期或被取代，無法區分；「讀不到」是另一回事（見下） |
| E12 | 先以 `approveAgent(0x000…000)` 移除、約 8 秒後重簽**同一把位址**→ 接受 | **已記錄、未採用**：兩次簽章之間若中斷，follower 會落在無授權狀態 |

回應欄位（E11）：`name`、`address`、`validUntil`（毫秒）。

**讀不到 ≠ 未授權**（設計決定 D5）：`extraAgents` 查詢失敗時，引擎與 API 一律當作 `unknown`——沿用上次已知狀態、
不告警「已到期」、不顯示「已到期」、不換金鑰。只有「查得到、而且清單裡沒有我們的位址」才是未授權。

#### 3. 系統現在怎麼運作（一段話版）

- **新授權一律 180 天**（減 1 小時）：onboarding 與續簽用同一個函式產生 `agentName`。
- **引擎每輪**以鏈上 `extraAgents` 為唯一真相：查詢時機是啟動第一輪、每 600 秒、金鑰檔（`agent.key`／`agent.next.key`）
  變動時、預備檔剛被寫入後 1800 秒內每輪、已知到期時刻前 15 分鐘起每輪、上一輪有掛單被拒且錯誤字串含 E6 片語時。
  **另外：引擎啟動後、第一次成功讀到鏈上之前，每輪都查**（R19）——讀取失敗不算一次查核、不開始 600 秒計時，下一輪（約 60 秒後）
  再試。理由：崩潰後被 systemd 自動重啟若剛好落在到期前約 10 分鐘內，一次暫時性的 HL 讀取失敗不能讓到期前自動平倉（第 8 節）完全失效。
  **成功讀到一次之後**，失敗照舊走 600 秒節奏；連續 6 次失敗的 warn 不變。
- 「使用中」的金鑰不在鏈上，但**正式檔或預備檔**在鏈上 → 引擎在**進程內**換簽章者（不重啟、不重算倍率）。
- 引擎在「未授權」時 `run_cycle` **照跑**（寫入被交易所拒絕，這是 12-21～12-23 的既有行為），只是多了偵測、告警、心跳。
- 客戶在儀表板「策略狀態」看得到到期日；剩 ≤30 天或已到期才出現「重新授權」按鈕。到期資訊由 **API 即時查鏈上**，不讀心跳。
  **API 的行程內快取（每帳號 300 秒）規則**（R17，`_agent_cache_put`／`_agent_cache_drop`）：
  - **只快取「確定」的結果**（`known: true`）。讀不到（`known: false`）不寫入，而且**會刪掉**該帳號既有的快取項目
    （只「不寫」不夠：舊項目可能描述的是續簽前的狀態）。
  - **續簽 payload 端點一律刪掉該帳號的快取、不再寫入**：客戶接著就要改變鏈上狀態，這一刻的狀態不值得記 300 秒。
  - **confirm 端點在回 409 `not_yet_onchain` 或 502 之前也先刪掉快取**（它自己的 `fresh` 查詢可能剛把「尚未上鏈」的舊狀態寫進去）；
    confirm 成功（200）則用新結果覆寫。
  - 前端按完「重新授權」並簽完之後進入「確認中」：先每 2 秒打 confirm（最多 5 次），仍未確認就改為**每 10 秒一次、最多 12 次（約 2 分鐘）**
    慢速輪詢 confirm，期間「重新授權」按鈕 disabled；成功即顯示「已更新授權」並刷新儀表板，12 次用完顯示「鏈上尚未確認。請稍後重新整理頁面查看。」。
    所以**新授權在這約 2 分鐘內上鏈**的話，畫面會自己更新，不必等 300 秒。
  - 殘留（接受）：慢速輪詢用完（顯示「鏈上尚未確認」）時，元件自己那次重新整理儀表板**就會把續簽前的狀態寫進快取**（不需要另外有人讀儀表板）。
    新位址若在這之後才上鏈，客戶照提示重新整理頁面，**最多 300 秒內仍看到舊到期日與「重新授權」按鈕**，之後下一次讀取自行轉正。
    遇到「我簽完了、重新整理還是舊的」的客訴，先查這一條（看鏈上 `extraAgents` 是否已是新位址），不是金鑰沒轉正。
- **金鑰服務讀不到時，儀表板顯示「—」而不是「已到期」**（R13）：API 判定授權時要比對金鑰服務回的位址；金鑰服務暫時讀不到、
  而鏈上清單非空（清單裡可能就有客戶剛續簽的新位址），這一次回 `known: false`，**不快取、並刪掉既有快取**（金鑰服務恢復後下一次請求就能判定），
  續簽 payload 端點同情況回 502「金鑰服務暫時不可用」、不備新金鑰。鏈上清單為空仍是「已到期」（清單空＝確定沒有授權，與金鑰服務無關）。
- **每輪結束前會再判一次到期視窗**（R14）：`run_cycle` 之後再呼叫一次 `handle_agent_expiry`。帶著回撤／成本熔斷的鎖進入最後 15 分鐘、
  而該鎖在同一輪被解開（冷靜期屆滿或客戶簽了立即恢復）並照常跟單時，當輪就會收尾並改上 `agent_expiry` 鎖，
  不讓最後 15 分鐘開的新倉留到授權失效之後。這次判定放在 `try/finally` 的 `finally`：`run_cycle` 拋例外時也會執行（例外照樣往外傳、心跳照發）。
  殘留：`run_cycle` 執行期間剛好跨過到期時刻時，第二次判定已不在視窗內。

**Telegram 告警節奏**（來源 `src/spark/agent_authz.py` 的 `ALERT_THRESHOLDS_DAYS = (14, 7, 3, 1)`、
`src/spark/copytrade/agent_watch.py`、`scripts/run_copytrade.py`）：

| 事件 | 等級 | dedup_key | 規則 |
|---|---|---|---|
| 到期前 14／7／3／1 天 | warn | `agent_expiring_<T>` | 剩餘 ≤ T 天時各一次；引擎在剩 2 天時才啟動只發「3 天」那則，不補發 14、7。文字含錢包地址、到期時刻（UTC）、剩餘天數、「到期前 15 分鐘會自動平倉並停止跟單」。續簽成功（到期日改變）後門檻重新計。發送失敗不記為已發，下次查核重送 |
| 到期前 15 分鐘（觸發平倉前） | critical | `agent_expiry_flatten` | 預告自動撤單＋全平＋停止跟單，見下方第 8 節 |
| 授權不在鏈上（已到期或被取代） | critical | `agent_unauthorized` | 第一次發現立即發，之後**每 86,400 秒重發**；文字含使用中的代理位址。**到期前已自動平倉、且引擎已向交易所確認帳戶清空時，最多發 3 則**（到期當下、+24h、+48h；文字改為「到期前已自動平倉並停止跟單（已向交易所確認無永續部位、無掛單）…重新授權後會自動恢復，不需人工處理」並標「第 n／3 則」），之後不再發；其餘情況不設上限、文字是「既有部位無人管理」（U8，2026-12-26 部署，細節見本節第 8 點） |
| 換用新金鑰成功 | info | `agent_rebound` | 預備或正式檔在鏈上，引擎已換簽章者 |
| 換用新金鑰失敗 | critical | `agent_rebind_failed` | 引擎仍用舊金鑰，寫入會被拒；看 journal，必要時見第 5 節 |
| 鏈上讀不到連續 6 次 | warn | `agent_check_unknown` | 只發一次；仍沿用上次已知狀態，**不**判成未授權。檢查 HL info API 連線 |
| 自動平倉流程拋例外 | critical | `agent_expiry_wind_down_failed` | 部位可能還在、鎖可能沒鎖死，**人工確認**（告警文字內附緊急全平指令） |
| 續簽後解鎖刪檔失敗 | critical | `agent_renewal_unlink_failed` | 鎖維持，需人工刪檔（第 8 節） |

#### 4. 查法

> ⚠️ **正式機沒有裝 `jq`**（2026-12-24 部署時發現）：本節帶 `jq` 的指令在正式機上會 `command not found`。
> `extraAgents`／`clearinghouseState` 是公開端點，改在本機跑；讀心跳與狀態檔改成 `sudo cat <檔> | python3 -m json.tool`（或 `python3 -c` 取欄位）。

**(a) 鏈上現況**（公開端點，本機或正式機都能跑；`user` 是客戶**錢包地址**，不是 account_id）：

```bash
# 主網；測試網主機是 api.hyperliquid-testnet.xyz
curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
  -d '{"type":"extraAgents","user":"0x<客戶錢包地址>"}' \
  | jq -c '.[] | {name, address, validUntil, utc: (.validUntil/1000 | todate)}'
# 回 [] ＝ 清單裡沒有任何授權（已到期或被取代）；curl 失敗／非 JSON ＝ 讀不到，不是已到期
```

一次列出所有 follower 的授權到期時刻（`account_id` 去掉開頭的 `f` 再補 `0x` 就是客戶地址）：

```bash
for u in $(systemctl list-units 'filet-follower@*' --no-legend --plain | awk '{print $1}'); do
  id=${u#filet-follower@}; id=${id%.service}
  echo "== $id"
  curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
    -d "{\"type\":\"extraAgents\",\"user\":\"0x${id#f}\"}" \
    | jq -c '.[] | {name, address, utc: (.validUntil/1000 | todate)}'
done
```

**(b) 引擎看到的**（心跳 `agent` 區塊；狀態根是 0700，所以要 sudo）：

```bash
sudo jq '{agent, killswitch_tripped, halt: .risk.halt, last_cycle}' \
  /var/lib/filet-exchange/engine/health/<account_id>.json
```

`agent` 五個欄位：`known`（引擎是否曾成功查到鏈上；`false`＝無監看或從未成功）、`status`（`authorized`／`unauthorized`；
`known` 為 `false` 時是 `null`）、`address`（引擎判定該用的代理位址，小寫）、`valid_until_ms`、`checked_at_s`（最後一次**成功**讀到鏈上的時間）。
**讀取失敗時 `status` 沿用上次成功讀到的值**（不會變成 `unknown`；D5），所以要看 `checked_at_s` 才知道這個狀態有多新——
`checked_at_s` 遠落後現在＝近來都讀不到鏈上（連續 6 次失敗會發一則 `agent_check_unknown` warn）。
`last_cycle.result == "agent_unauthorized"` ＝引擎判定授權不在鏈上（儀表板 `status.signal_source_ok` 會因此是 false）。
舊版引擎的心跳沒有 `agent` 鍵，面板上兩格顯示未知，不是錯誤。

**(c) 面板**：`/api/ops/health` 是 admin 錢包登入的瀏覽器 session 才打得開（ssh 的 curl 拿不到，見 §5.8l）。
`followers[]` 每列多兩格：`agent_status`、`agent_valid_until_ms`（心跳無此欄位 → 兩者 `null`）。
客戶看到的 `/api/me/dashboard` → `status.agent`：`{known, authorized, valid_until, days_left, renewable}`。

**(d) 引擎的告警去重狀態檔**：`/opt/filet/state/<account_id>/var/copytrade/agent_alerts.json`
（`{"valid_until_ms", "sent": [已發的天數門檻], "unauthorized_alerted_at_s", "unauthorized_alert_count", "unknown_streak"}`；`unauthorized_alert_count`＝本次未授權期間已送達幾則，授權回來就歸零；2026-12-26 部署前寫的檔沒有這個鍵，讀取時當 0）。
讀不到或格式壞時引擎當作全新狀態，最壞結果是重發一次告警，**不會**影響跟單。

```bash
sudo cat /opt/filet/state/<account_id>/var/copytrade/agent_alerts.json
```

**(e) 金鑰檔與各自的位址**（只印位址，不印私鑰；金鑰目錄是 `filet-engine` 的 0700）：

```bash
sudo ls -l /etc/filet/keys/<account_id>/        # agent.key、agent.next.key（續簽中才有）、agent.key.retired-<epoch>（轉正過才有）
sudo -u filet-engine /opt/filet/spark/.venv/bin/python -c '
import glob
from eth_account import Account
for p in sorted(glob.glob("/etc/filet/keys/<account_id>/agent*key*")):
    print(p.rsplit("/", 1)[1], Account.from_key(open(p).read().strip()).address.lower())
'
```

把這裡的位址與 (a) 的 `address` 對照，就知道哪一把在鏈上。**絕不要 `cat` 金鑰檔。**

#### 5. 部署順序與理由（跟單中）

整包部署照 §3.2（兩段 rsync、chown ubuntu → uv sync → chown root）。**重啟順序與 §9.2 不同，照這裡**：

```bash
sudo systemctl restart filet-keysvc.service && sudo systemctl status filet-keysvc.service --no-pager   # 1. 金鑰服務
sudo systemctl restart filet-api.service    && sudo systemctl status filet-api.service --no-pager      # 2. API
/opt/filet/spark/deploy/reload_follower.sh                                                             # 3. 逐一重啟 follower
NEXT_PUBLIC_SITE_ORIGIN="https://trade.filet.app" bash /opt/filet/spark/deploy/ops/web_build_swap.sh     # 4. 前端（§4.2）
```

- **為什麼 keysvc 在最前**：新 API 會對金鑰服務發 `stage`／`staged_address`／`promote` 三個新操作；舊 keysvc 不認得。
- **為什麼 API 在 follower 之前**：兩個方向都相容（新 API 讀舊心跳＝`agent` 兩格為 null；舊 API 讀新心跳＝`read_heartbeat`
  不驗欄位集，多出的 `agent` 鍵被忽略），所以順序不是為了相容，而是讓客戶在引擎升級之前就已經看得到到期日與續簽。
- **為什麼前端在最後**：它呼叫的兩個新端點（`/api/me/agent/renewal/payload`、`/api/me/agent/renewal/confirm`）要先存在。
- ⚠️⚠️ **引擎重啟的第一輪會重算倍率，有倉位先評估**：重啟前先看該 follower 目前有沒有倉位與掛單、leader 是否剛動作；
  `reload_follower.sh` 是逐個重啟（間隔 3 秒），不要改成同時重啟全部。這與一般 follower 重啟的注意事項相同，只是這次**必須**重啟
  每一顆才會啟用新監看。
- ⚠️ **部署前先跑 §4(a) 的一次列出**，確認沒有 follower 的授權剩餘 ≤15 分鐘或已過期：新引擎一啟動第一輪就會查鏈上，
  剩餘 ≤15 分鐘會**立刻自動平倉**（第 8 節）。已知案例（2026-12-24 時點）：`0x6b3e7…c232c` 授權 2026-12-27 14:45 UTC 到期，
  使用者裁決（U4）它不趕本功能、到期後由錢包主人到 HL 官網手動重簽——**若在它到期前升級該顆引擎，引擎會在 14:30 UTC 自動平倉停跟**，
  錢包主人重簽後（E9）才會自動恢復。**這是部署前要先由使用者決定的事**（R12、R15），兩個選項與後果：
  - **升級它**：2026-12-27 14:30 UTC 引擎自動平倉停跟；錢包主人在到期前用儀表板「重新授權」續簽（換新金鑰）則不中斷、不平倉；
    到期後才重簽則平倉停跟期間無跟單，重簽後（E9）自動恢復。
  - **跳過它**：維持舊行為——到期後部位無人管理，直到有人到 HL 官網手動重簽（U4）。
    ⚠️ **而且有一個額外風險（R18）**：前端上線後，被跳過那位客戶的儀表板**一樣會出現「重新授權」按鈕**（API 與前端是共用的，
    剩 ≤30 天就出現；`0x6b3e7…` 在 12-27 到期前必然已在這個範圍內）。他一按並簽完，新金鑰**同名取代舊金鑰**（E5），舊金鑰立刻失效；
    而被跳過的那顆引擎還在跑舊程式——記憶體裡拿的是舊金鑰、**沒有授權監看**——所以之後每一筆單都被交易所拒絕、心跳照報 ok、**沒有任何告警**。
    這就是 2026-12-21 事故的形態，而且發生在原本到期日**之前**（部位無人管理的時間比「維持舊行為」更早開始）。處置二擇一（可並用）：
    - (a) **先告知該錢包主人**：到期後到 HL 官網重簽（U4），**不要用儀表板的「重新授權」**；
    - (b) **一旦發現他在儀表板續簽了**（§4(a) 的 `extraAgents` 位址變了、或 §4(e) 看到 `agent.next.key` 出現／`agent.key` 位址改變），
      **立刻重啟該 follower**（新程式啟動時讀到轉正後的 `agent.key`；⚠️ 重啟第一輪會重算倍率，有倉位先評估）。
    後續風險：若他之後又到 HL 官網重簽**舊**位址，會把新金鑰擠掉（同名取代），金鑰檔（`agent.key` 已是新位址）與鏈上再次不一致，
    處置見第 6 節(乙)的「還原」（舊金鑰留在 `agent.key.retired-*`）。
    **結論：「跳過」不是零風險的保守選項**——升級與跳過各有風險，兩個選項的風險並列，交使用者決定（R12、R18）；
    主線程的建議是全部一起升級。
    **→ 2026-12-24 使用者裁決：全部一起升級**（原話「看起來沒問題啊，部署上正式吧」）。兩顆引擎當日都已是新版；
    `0x6b3e7…` 若沒有在 2026-12-27 14:30 UTC（台北 22:30）前用儀表板「重新授權」續簽，會在那一刻自動平倉並停止跟單，重簽後自動恢復。
- **要跳過某一顆（例如 `0x6b3e7…`）**：`reload_follower.sh` 一律重啟全部、沒有排除參數，所以跳過要改用逐一重啟並排除單顆
  （把 `<要跳過的 account_id>` 換成該顆的 account_id，例如 `f` ＋ 地址去掉 `0x`）：

```bash
SKIP='filet-follower@<要跳過的 account_id>.service'
for u in $(systemctl list-units 'filet-follower@*' --no-legend --plain | awk '{print $1}'); do
  [ "$u" = "$SKIP" ] && { echo "skip $u"; continue; }
  echo "restarting $u ..."; sudo systemctl restart "$u" || echo "  FAILED: $u"; sleep 3
done
```

  ⚠️ **「不重啟」本身不是保證**：程式已經換新，被跳過的那一顆**之後只要因任何原因重啟**（崩潰後 systemd 自動重啟、主機重開）就會跑新版，
  並在到期前 15 分鐘自動平倉。要保證它不在到期前自動平倉，另在它的 env（`/etc/filet/followers/<account_id>.env`）先加一行
  `COPY_AGENT_EXPIRY_FLATTEN=false`（**下次啟動才生效**；只關觸發、不關續簽後解鎖，R7）；錢包主人重簽後移除該行並重啟該 follower。
- 新增 env 只有 `COPY_AGENT_EXPIRY_FLATTEN`（可省略，缺省＝開），不需要改任何 unit 檔或範本。
- 部署後驗收：每顆 follower 的心跳 `agent.known == true`、`agent.status == "authorized"`、`agent.address` 等於鏈上的一個位址
  （§4(b)）；`sudo journalctl -u 'filet-follower@*' --since '10 min ago' -p warning` 沒有 HL 429（引擎基準查詢頻率是每顆每 600 秒一次，
  平倉視窗與續簽視窗內每輪一次，**權重未量測**）。

#### 6. 手動救援

**(甲) 客戶已簽新位址、但引擎沒換**（心跳 `agent.address` 仍是舊位址，或 `agent_unauthorized` 持續）：

1. §4(a) 查鏈上：新位址（§4(e) 的 `agent.next.key` 或 `agent.key` 位址）在不在 `extraAgents`？**不在**＝客戶其實還沒簽成功，
   不是我們的問題（客戶端會看到 HL 回的錯誤訊息，例如第 6 節(丙)）。
2. 在鏈上、但引擎沒換：先看是不是收到了 `agent_rebind_failed` 或 `agent_check_unknown`（前者看 journal 原因，後者查 HL 連線）。
3. 輕量催促（不重啟）：`sudo -u filet-engine touch -c /etc/filet/keys/<account_id>/agent.next.key`——檔案簽名（inode＋mtime）一變，
   引擎下一輪就重查並換用。若預備檔已不存在（已轉正），金鑰檔早已變動、引擎本來就會重查，這一步不適用。
   ⚠️ **不要拿掉 `-c`**：`-c` ＝檔案不存在時**什麼都不做**。沒有 `-c` 的 `touch` 在預備檔不存在時會建出一個**空的、權限不對**的
   `agent.next.key`（通常 0644），之後金鑰服務的 `stage`／`staged_address` 會在權限檢查拋錯，續簽與確認一律 502「金鑰服務暫時不可用」，
   要人工刪掉那個空檔才恢復。
4. 還是不換 → 最後手段是重啟該 follower：`sudo systemctl restart filet-follower@<account_id>`。啟動時引擎以 `agent.key` 為使用中、
   發現預備檔在鏈上就會換。⚠️ **重啟第一輪會重算倍率，有倉位先評估**（見第 5 節）。

**(乙) 轉正失敗**（客戶已在鏈上換新位址，但 `agent.next.key` 還在、`agent.key` 還是舊的）：

- 通常**不需要處理**：引擎能直接用預備檔（D8），API 在客戶下一次打開儀表板或按確認時會再試一次轉正；只有 API 轉正失敗才會留下這個狀態。
  `status.agent` 仍會顯示 `authorized: true`（以鏈上為準）。
- 轉正的順序是「先把 `agent.key` 硬連結成 `agent.key.retired-<epoch>`，再 `os.replace` 預備檔」，全程 `agent.key` 存在。所以：
  - 只做了第一步（`agent.key.retired-*` 與 `agent.key` 是同一個 inode、`agent.next.key` 還在）→ 無害，下次轉正會接續。
  - 做完第二步但 keysvc 回報錯誤（`agent.next.key` 已消失、`agent.key` 是新位址）→ API 比對 `keysvc.address` 後會自動修正 DB。
- 要把 `agent.key` **還原**成舊的（只在確認舊位址**仍在鏈上**、而新的不在時才做）：

```bash
# 以 filet-engine 身分、用 rename 保持 agent.key 永遠存在（cp -p 保留 600）
sudo -u filet-engine sh -c 'cd /etc/filet/keys/<account_id> \
  && cp -p agent.key.retired-<epoch> agent.key.restore && mv agent.key.restore agent.key'
```

  還原後引擎偵測到金鑰檔變動會重查；API 下一次解析會把 DB 位址自癒回來（§4(e) 驗證位址）。

**(丙) `User has pending agent removal`（E7）**：客戶剛簽過一次、馬上又簽第二次被 HL 拒。我們這邊**什麼都不用做**：
預備金鑰仍在（`stage` 冪等，重按不會重生）；請客戶**稍後**再按一次「重新授權」。持續多久**未量測**；若客戶反覆被拒超過數小時再回來查。

**(丁) 引擎進入「未授權」且客戶不會用儀表板**：請客戶到 HL 官網（`https://app.hyperliquid.xyz/API`）**原位址重簽**。
⚠️ 限制：**只有已到期才行（E9）**；授權還有效時重簽同一位址會被拒（E4：`Extra agent already used.`）。官網重簽不帶 `valid_until`，
所以只有 **90 天**（E1），並且 90 天後又會到期；之後請他改用儀表板續簽（180 天）。重簽成功後，引擎下一次查鏈上時看到使用中位址回到鏈上 → `authorized` →
若有 `agent_expiry` 的鎖會自動解除（第 8 節）。**官網重簽後最慢約 10 分鐘恢復**，與引擎有沒有重啟過無關：判成未授權之後引擎不再保留到期時刻
（`decide` 對 `unauthorized` 不帶 `valid_until_ms`），`should_check` 的「已知到期時刻已過就每輪查」不再成立，之後只剩每 600 秒（`CHECK_INTERVAL_S`）
的定時查詢；要更快就重啟該 follower（啟動第一輪必查，仍須照第 5 節先確認倉位）。

#### 7. `agent.key.retired-*` 的清理原則

- 每次轉正會留一個 `agent.key.retired-<epoch>`（epoch 秒）＝被取代的舊正式金鑰。**程式不會自動刪**（刻意：它是第 6 節(乙)的還原來源）。
- 它們是私鑰檔，權限與 `agent.key` 一樣（目錄 700、檔 600、`filet-engine` 所有），**不要複製出該目錄、不要貼進任何對話或 ticket**。
- 清理前先確認：用 §4(e) 的指令印出它的位址，再用 §4(a) 確認該位址**不在** `extraAgents`（被取代的舊位址在同名取代後立刻失效，E5）。
  只有「不在鏈上」且距轉正已超過一個你覺得夠的觀察期（建議至少 7 天，期間沒有 `agent_unauthorized`），才刪那一個檔：

```bash
sudo -u filet-engine rm /etc/filet/keys/<account_id>/agent.key.retired-<epoch>
```

- **絕不刪** `agent.key`、`agent.next.key`。位址仍在 `extraAgents` 的 retired 檔不要刪。

#### 8. 到期前 15 分鐘自動平倉停跟（U5，使用者裁決 2026-12-24）

**為什麼**：授權一過期，引擎就無法下單，既有部位沒人管。所以在到期前最後 15 分鐘先走一次**既有**的受控收尾（`killswitch.trip`：
先寫鎖 → 撤全部掛單 → reduce-only 全平 → 覆寫鎖 → 告警），不是另一套平倉邏輯。

**觸發條件**（`scripts/run_copytrade.handle_agent_expiry`，常數 `EXPIRY_FLATTEN_LEAD_S = 900`，全部同時成立）：

1. 使用中代理的已知到期時刻 `vu` 滿足 `0 < vu − 現在 ≤ 900 秒`（`in_flatten_window`）；
2. 本輪授權狀態是 `authorized`，或 `unknown` 但帶著**上次成功讀到**的 `vu`（到期時刻是該位址的鏈上常數，讀不到不代表它變了）；
3. 目前沒有任何鎖（`is_tripped` 為假）；
4. `COPY_AGENT_EXPIRY_FLATTEN` 不是 `false`。

**每輪開頭與結束前各判一次**（R14）：開頭那次在 `agent_watch.tick` 之後、`run_cycle` 之前；結束前那次在 `run_cycle` 之後，
放在 `try/finally` 的 `finally`——`run_cycle` 拋例外時也會執行（例外照樣往外傳、心跳照發）。條件 3 因此在「開頭帶著別種鎖、
鎖在本輪 `run_cycle` 內被解開」的情況下，由結束前那次補上。

視窗內引擎**每輪**重查鏈上，所以若客戶在最後 15 分鐘內完成續簽（換到新金鑰、到期日延後），就不會平倉。
`vu` 已過（≤ 0）**不觸發**（已無法下單，平倉單只會被拒）；`unauthorized` 不觸發。**沒有部位也照樣寫鎖**：最後 15 分鐘不得再開新倉。
觸發時先發 critical `agent_expiry_flatten` 預告，再執行收尾。

**鎖**：`/opt/filet/state/<account_id>/var/copytrade/killswitch.tripped`，檔內 `reason` ＝ `agent_expiry`（`killswitch.REASON_AGENT_EXPIRY`）：

```bash
sudo jq '{reason, tripped_at, phase}' /opt/filet/state/<account_id>/var/copytrade/killswitch.tripped
```

這個 reason **不在**冷靜期自動恢復清單、也不在客戶自助解鎖清單：冷靜期過了不會解、客戶的「立即恢復跟單」也解不開
（心跳 `risk.halt.resumable` 為 false）。**唯一的解法是續簽。**

**解鎖條件**（`killswitch.rearm_after_agent_renewal`，每輪在視窗外檢查）：鎖的 `reason` 是 `agent_expiry`，**且**本輪判定
`authorized`、`vu − 現在 > 900 秒`（＝已續簽到遠期）→ 自動刪鎖、發 info「代理授權已更新，解除到期鎖定、恢復跟單」，下一輪起照常跟單
（依 leader 現況重新建倉，需要承擔重新進場的成本）。其他 reason 的鎖（回撤、成本熔斷、leader 撤銷、owner_close、營運緊急停機）一律不動。不清任何高水位。
鎖的 `phase` 若停在 `flatten_in_progress`（收尾中途崩潰）屬於既有情況，見 §5.5.4 末段。

**鎖定期間 Telegram 會看到什麼（U8，2026-12-26 部署起）**——分兩種情況，差別在引擎有沒有**親自向交易所確認帳戶已清空**：

**(一) 已確認清空（正常情況）**。自動平倉寫完鎖（`phase` ＝ `complete`）之後，引擎每輪用一個只讀、嚴格檢查回應格式的讀取
（`HyperliquidAdapter.account_is_flat`，先讀掛單、後讀部位）問交易所「這個帳戶還有沒有永續部位、有沒有掛單」。
**連續 3 輪（每次相隔至少 30 秒，約兩分鐘）都讀到兩者皆無**才寫一個標記檔；中間任何一次讀到東西、讀不到、或引擎重啟，就從 0 重數：

```bash
sudo cat /opt/filet/state/<account_id>/var/copytrade/agent_expiry_flat.json   # {"tripped_at": "<與鎖檔相同>", ...}
sudo journalctl -u 'filet-follower@<account_id>' --since '-1h' | grep '到期鎖清空標記已寫入'
```

標記檔寫入後就不再重讀交易所，Telegram 只會有：

1. 到期前 15 分鐘：`agent_expiry_flatten` 預告一則＋`trip` 的總結一則（撤單／平倉結果；結尾寫「錢包主人重新授權後自動解除，請勿手動刪檔」）。
   鎖檔沒有殘留旗標時，平倉後的 300 秒內（確認進行中）不發每 15 分鐘的那兩則。
2. 到期當下、+24 小時、+48 小時：`agent_unauthorized` 各一則，共**最多三則**，文字是
   「代理授權已到期：錢包 …。到期前已自動平倉並停止跟單（已向交易所確認無永續部位、無掛單）；錢包主人到儀表板按重新授權後會自動恢復，不需人工處理（請勿手動刪除鎖定檔）。（第 n／3 則，每天一則）」。
3. 第三則之後**不再有任何提醒**，直到錢包主人續簽（解鎖時發一則 info）。這段期間要知道哪些帳號還鎖著，看 §4(b) 的心跳
   （`killswitch_tripped`、`risk.halt.reason == "agent_expiry"`）或營運面板，不是看 Telegram。

**(二) 還沒確認清空（需要人看）**。只要下列任一成立，標記檔就不會寫，平倉 300 秒後（鎖檔有殘留旗標則立即）Telegram 維持**改動前的大聲行為**——每 15 分鐘兩則
（warn `rearm_blocked:agent_expiry`「維持鎖定…」＋critical `tripped`「kill switch 已 tripped…」）、`agent_unauthorized` 每天一則**不設上限**且文字是「既有部位無人管理」：

- 交易所還看得到部位或掛單（撤單失敗、平倉單只成交一部分、平倉後又有成交）；**客戶自己在同一個錢包留的現貨掛單也算**（這類客戶會一直是 (二)）；
- 交易所讀不到，或回應格式不對（`account_is_flat` 一律拋錯、視為沒讀到；日誌有 warning）；
- 鎖檔的 `phase` 停在 `flatten_in_progress`（收尾中途崩潰）；
- 標記檔寫不進去（磁碟／權限；日誌有「到期鎖清空標記寫入失敗」）；
- 根本沒有 `agent_expiry` 鎖（`COPY_AGENT_EXPIRY_FLATTEN=false`、引擎在最後 15 分鐘沒在跑、或授權被客戶在別處取代）。

確認進度（已連續幾輪讀到清空）只放在引擎記憶體，查不到、重啟歸零；日誌只在「讀取失敗／格式不對」與「標記寫入」時有 warning，讀到「還有東西」時不寫日誌。
所以「為什麼一直沒確認」要直接去看交易所。

看到 (二) 的訊息 = **去交易所確認這個帳戶真的沒有部位與掛單**；有的話需要錢包主人自己處理（授權已到期，引擎下不了單）。
帳戶後來變清空（例如主人手動平掉），連續 3 輪讀到之後就會寫標記檔、轉成 (一)。標記檔綁定鎖檔的 `tripped_at`：續簽解鎖後再次到期會產生新的鎖，舊標記自動失效、重新確認。

**不要手動刪鎖檔，也不要手動建或改標記檔**：視窗內刪鎖，下一輪會再平倉一次；到期後刪鎖，引擎的單也只會被交易所拒絕；手動建標記檔等於跳過「向交易所確認」這一步。正確的恢復方式只有續簽（上方「解鎖條件」）。

其他原因的鎖（回撤、成本熔斷、leader 撤銷、owner_close、營運緊急停機、鎖檔內容讀不到）的訊息逐字不變。
2026-12-24 部署到本次部署之間的版本，`agent_expiry` 鎖不分情況一律走 (二) 的每 15 分鐘兩則（當時文字寫「只能人工處理」「re-arm＝人工刪除該檔」，對這種鎖不適用）。

**關閉開關 `COPY_AGENT_EXPIRY_FLATTEN=false`**（每帳號，寫在 `/etc/filet/followers/<account_id>.env`，**不熱載入，改完要重啟該 follower**）：

- **只關「觸發平倉」**，**不關「續簽後解鎖」**（plan R7）：關掉之後，已存在的 `agent_expiry` 鎖在續簽後仍會自動解除。
- 其餘監看（偵測、告警、換金鑰、心跳）照舊。
- 缺省＝開；寫 `false` 才關。要全面關掉就對每個 follower 的 env 各加一行並逐一重啟。

**誤觸後的人工處置**（鎖了但授權其實沒有要到期／客戶已續簽但沒解開）：

1. 先確認鏈上授權真的有效且到期日在 15 分鐘以後：§4(a)。**沒確認就不要動鎖。**
2. 若引擎本來就會自動解鎖（授權已續簽到遠期），等一輪即可，不用動手。
3. 若到期日仍在 15 分鐘視窗內（例如誤判）：**先**關開關——env 加 `COPY_AGENT_EXPIRY_FLATTEN=false` 並重啟該 follower
   （部位已被平掉，重算倍率的風險很低，但仍照第 5 節確認），**再**刪鎖。順序反過來會在下一輪被再次平倉。
4. 刪鎖（等同人工 re-arm；既有 kill switch 段落〔§5.5 下架 leader、§5.5.4〕寫的也是「刪 ARM 檔」。引擎每輪都重新檢查鎖檔是否存在，
   而它自己的續簽解鎖路徑就是在進程內 unlink 同一個檔，所以**刪檔本身不需要重啟**）：

```bash
sudo rm /opt/filet/state/<account_id>/var/copytrade/killswitch.tripped
sudo journalctl -u filet-follower@<account_id> --since '3 min ago' --no-pager -o cat | tail   # 確認無 Traceback
```

5. 事後確認心跳 `killswitch_tripped` 變回 `false`（§4(b)），且客戶儀表板不再顯示「已停止」。

**代價與殘留（已知並接受）**：客戶若拖到最後 15 分鐘才續簽，部位會先被平掉（實現損益、付手續費），續簽後再依 leader 現況重新建倉；
所以 14／7／3／1 天的提醒文字都寫明這件事。仍會留下無人管理部位的情形：引擎在最後 15 分鐘沒在跑、平倉單被交易所拒絕或部分成交
（走既有殘留暴險告警）、`COPY_AGENT_EXPIRY_FLATTEN=false`、授權不是自然到期而是被客戶在別處取代或移除（沒有預告）。

#### 9. 客戶會看到什麼（plan R11／Task 7B）

- **到期前 15 分鐘起**（自動平倉後）：儀表板「策略狀態」徽章是「已停止」；**到期後**徽章改為「授權已到期」（中性灰，不是紅框）。
- 策略狀態卡多一行中性說明：「授權到期前，系統已自動平倉並停止跟單；重新授權後會自動恢復。」
- **不會**顯示「已完成平倉並撤銷」那張指引卡——那張卡是給客戶自己按「平倉並撤銷」的人看的，內容會引導他去 HL 移除 API wallet，與這裡「續簽後自動恢復」相反。
- 設定頁風控區顯示一段中性提示（不是告警框）：「跟單目前因授權到期而停止（系統已在到期前自動平倉），不是風控門檻被觸發。重新授權後會自動恢復。」
  並附連結回儀表板；不顯示觸發原因、冷靜期、預計自動恢復時間、恢復按鈕。`/api/me/risk` 的 `halted.resume_at` 在此原因下一律為 `null`。
- 判定來源：心跳 `risk.halt.reason == "agent_expiry"`（引擎 `killswitch.halt_status` 產出），API 投影成 `/api/me/dashboard` 的
  `status.halt_reason`（只有 `"agent_expiry"` 或 `null` 兩種值，且心跳必須新鮮、`killswitch_tripped` 為 true）。其他原因的熔斷呈現**逐字不變**。
- 到期前 ≤30 天起「重新授權」按鈕出現（已到期時為主要樣式）；標籤旁有 `ⓘ` 說明（hover／focus／點擊才展開）。客戶點「重新授權」→ 錢包簽一次
  `approveAgent` → 儀表板自動確認並更新到期日；客戶不需要做任何其他事。

#### 10. 到期後「到 HL 官網手動重簽」這條既有救援路徑的限制

見第 6 節(丁)：到期**後**才能原位址重簽（E9）；到期**前**重簽同一位址會被拒（E4），要續簽只能走儀表板（換新位址）；官網重簽沒有 `valid_until`，只有 90 天（E1）。

## 6. nginx + certbot

```bash
sudo apt-get install -y nginx certbot python3-certbot-nginx

sudo mkdir -p /var/www/certbot   # ACME challenge webroot（nginx-filet.conf 已配置此路徑）

# 部署本文件配套的反代設定，把 FILET_DOMAIN_PLACEHOLDER 換成實際網域
sudo cp /opt/filet/spark/deploy/nginx-filet.conf /etc/nginx/sites-available/filet
sudo sed -i 's/FILET_DOMAIN_PLACEHOLDER/'"實際網域"'/g' /etc/nginx/sites-available/filet
sudo ln -sf /etc/nginx/sites-available/filet /etc/nginx/sites-enabled/filet
sudo rm -f /etc/nginx/sites-enabled/default   # 移除預設站台，避免落到錯的 server block

# 先跑 certbot 取憑證（用 --nginx 外掛，會自動改寫 ssl_certificate 路徑並設 HTTP→HTTPS）
sudo certbot --nginx -d 實際網域 --redirect --agree-tos -m 你的email

sudo nginx -t          # 驗收：syntax is ok / test is successful
sudo systemctl reload nginx
sudo systemctl status nginx --no-pager   # 驗收：active (running)

# certbot 自動續期（Ubuntu 22.04 的 certbot 套件已含 systemd timer，確認它存在即可）
systemctl list-timers | grep certbot   # 驗收：有一條 certbot.timer
```

> `deploy/nginx-filet.conf` 的 `/api/` upstream 寫死 `127.0.0.1:8700`——這是
> `filet-api.service` 裡 `FILET_API_PORT` 的**預設值**（`scripts/run_api.py` 未設定時也是
> 8700）。若部署時特意覆寫 `FILET_API_PORT`，這裡的 nginx upstream port 要同步改，
> 否則會出現「systemctl status 正常但外部一律 502」的假故障——兩邊必須讀同一個埠號
> （工程原則 1：同源同單位比較，此處是「同一個埠號常數」）。

---

## 7. 環境變數檔位置與權限（部署日調整）

- `filet-keysvc.service`、`filet-api.service` 目前用 unit 檔內的 `Environment=` 行內宣告
  （非 secrets 部分可接受）。`filet-follower@.service` 已經用 `EnvironmentFile=/etc/filet/followers/%i.env`
  （見該檔第 12 行）——這是唯一含真正敏感值（Telegram token 等）的 unit，`.env` 檔本身
  640 filet-engine:filet-engine（見 `deploy/follower.env.example` 檔頭註解）。
- **本 runbook 不改動任何既有 `deploy/*.service`**（紅線）。若部署當下想把 `filet-api.service`
  的 `FILET_BUILDER_ADDR` 等改成 `EnvironmentFile=/etc/filet/api.env`（600 filet-api）而非行內
  `Environment=`——這是合理的加固方向（行內值會出現在 `systemctl cat`／`ps` 環境可見範圍，
  `EnvironmentFile` 較不會意外印在指令列輸出），但**留給部署日視情況決定**，不在本次
  runbook 產出範圍內動手改 unit 檔。若採用，記得：
  1. `sudo install -m 600 -o filet-api -g filet-api /dev/null /etc/filet/api.env`
  2. 把 `Environment=FILET_...=` 行內值搬進 `/etc/filet/api.env`（`KEY=value` 格式，不含 `Environment=` 前綴）
  3. unit 檔加一行 `EnvironmentFile=/etc/filet/api.env`
  4. `systemctl daemon-reload && systemctl restart filet-api`

---

## 8. 實機驗收清單（移交自 `docs/superpowers/plans/2026-07-17-m2-publicapi.md` 的部署清單）

以下每項附確切指令與預期輸出；全部通過才算部署完成，缺一項就是未完工。

### 驗收 1：filet-api 讀不到 agent key（非託管不變量的實機證明）

```bash
# 先用 key-service 生一把測試用 agent key（不影響任何真實帳號——account_id 自訂測試值）
# 走正常路徑：透過已啟動的 filet-api，呼一次 onboarding agent 生成端點會更貼近真實情境；
# 若還沒接前端，可直接用 python 對 socket 送一筆 generate 測試。
# ⚠️ 必須以 filet-api 身分執行（2026-07-19 實機部署修正）——SO_PEERCRED 白名單
# （FILET_KEYSVC_ALLOWED_UIDS，見 §5.2）只認 filet-api 的 uid，用 filet-engine 呼會被拒絕：
sudo -u filet-api /opt/filet/spark/.venv/bin/python - <<'PY'
import socket, json
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect("/run/filet/keysvc.sock")
s.sendall((json.dumps({"op": "generate", "account_id": "deploytest0000000000000000000000000000"}) + "\n").encode())
print(s.recv(4096))
PY
# 預期：{"ok": true, "agent_address": "0x...", ...} 之類的 JSON（確認 keysvc 正常運作，
# 且走的是生產真實路徑——這是唯一被白名單允許呼 generate 的身分）

sudo -u filet-api ls /etc/filet/keys
# 預期：ls: cannot open directory '/etc/filet/keys': Permission denied

sudo -u filet-api cat /etc/filet/keys/deploytest0000000000000000000000000000/agent.key
# 預期：cat: /etc/filet/keys/deploytest0000000000000000000000000000/agent.key: Permission denied
# 驗收意義：filet-api 生得出 key（上面 generate 成功），卻讀不到 key 檔本身——
# 這正是非託管不變量要證明的事（生成與持有分離），不是同一件事的兩個弱驗證。

sudo -u filet-dashboard cat /etc/filet/keys/deploytest0000000000000000000000000000/agent.key
# 預期：同上 Permission denied（filet-dashboard 連 filet-engine 群組都不在，權限更嚴）
```

### 驗收 2：SO_PEERCRED 實測（非白名單 uid 連 socket 被拒）

```bash
# file-mode 層：filet-dashboard 不在 filet-engine 群組，connect() 本身就該被拒——
# 這一步先確認「連都連不上」（第一道防線）：
sudo -u filet-dashboard /opt/filet/spark/.venv/bin/python - <<'PY'
import socket
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
try:
    s.connect("/run/filet/keysvc.sock")
    print("UNEXPECTED: connected")
except PermissionError as e:
    print("OK denied at file-mode layer:", e)
PY
# 預期：OK denied at file-mode layer: ...

# SO_PEERCRED 層：建一個「有 group 權限但不在允許 uid 清單」的測試帳號，證明第二道防線
# 獨立生效（不是只靠檔案權限）：
sudo useradd --system --no-create-home --shell /usr/sbin/nologin filet-test-peer
sudo usermod -aG filet-engine filet-test-peer

sudo -u filet-test-peer /opt/filet/spark/.venv/bin/python - <<'PY'
import socket, json
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect("/run/filet/keysvc.sock")   # file-mode 這關會過（在 group 裡）
s.settimeout(3)
s.sendall((json.dumps({"op": "address", "account_id": "x"}) + "\n").encode())
try:
    data = s.recv(4096)
    print("recv:", data)   # 預期空 bytes（server 直接關連線，不回應）
except socket.timeout:
    print("timeout (server never responded)")
PY
# 預期：recv: b''（server 授權失敗時直接關閉連線，不處理請求）

sudo journalctl -u filet-keysvc --since "2 min ago" | grep "拒絕未授權連線"
# 預期：至少一行「keysvc 拒絕未授權連線」——證明 SO_PEERCRED 檢查確實擋下了 filet-test-peer

# 清理測試帳號
sudo userdel filet-test-peer
```

### 驗收 3：8700/3000 只在本機通、外網只走 nginx

```bash
# 本機直連後端服務——應該通（這是 nginx upstream 的目標）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8700/api/auth/nonce?address=0x0000000000000000000000000000000000000000
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/
# 預期：印出 HTTP 狀態碼（4xx/2xx 皆代表有連上；重點是「連得上」不是特定碼）

# 確認監聽位址只在 127.0.0.1，沒有 0.0.0.0（這是「外網連不到」的根本保證，不是只靠 ufw）
ss -tlnp | grep -E ':(8700|3000)\b'
# 預期：兩行都是 127.0.0.1:8700 / 127.0.0.1:3000，看不到 0.0.0.0:8700 或 0.0.0.0:3000

# 從外部機器（非 Lightsail 本機，例如你的筆電）測試直連應該連不上：
curl -m 3 http://FILET_LIGHTSAIL_IP_PLACEHOLDER:8700/
curl -m 3 http://FILET_LIGHTSAIL_IP_PLACEHOLDER:3000/
# 預期：connection timed out / connection refused（ufw 未開放這兩個埠，且服務本身只聽 127.0.0.1）

# 從外部機器經 nginx（443）測試應該連得上：
curl -sk -o /dev/null -w '%{http_code}\n' https://FILET_DOMAIN_PLACEHOLDER/
curl -sk -o /dev/null -w '%{http_code}\n' https://FILET_DOMAIN_PLACEHOLDER/api/auth/nonce?address=0x0000000000000000000000000000000000000000
# 預期：印出 HTTP 狀態碼（連得上、有回應）
```

### 驗收 4：上線前／每次部署後的四層回歸（2026-09-02 建立，plan `docs/superpowers/plans/2026-09-02-golive-regression.md`）

<!-- 2026-09-02: 對外上線前最後回歸建立的固定流程。當天用它抓到：日報自 7/28 起連續 36 天失敗、
explore 磁碟快取從未生效、ledger 漏收 internalTransfer（幻影回撤面）、精靈重整後跳過 verify
（客戶永不啟用）。四層缺一層就會漏掉其中至少一項。 -->

| 層 | 指令 | 抓什麼 | 需要 |
|---|---|---|---|
| 1 離線 | `uv run pytest -q && uv run ruff check src tests scripts && (cd web && npm test && npm run typecheck)` | 邏輯回歸 | 無 |
| 2 真鏈契約＋E2E | `uv run pytest -m integration tests/integration -q -p no:cacheprovider`（順序：`test_hl_contract.py` → `test_e2e_noncustodial.py` → `test_adapter_testnet.py`，後兩者要一起跑且 E2E 在前） | HL 欄位漂移（testnet＋mainnet 唯讀）、非託管全流程（SIWE→keysvc→鏈上授權→簽章→watcher→引擎鏡像→pause→close-all）、builder fee 實收 | Keychain `spark/filet-testnet-faucet:main`（水龍頭 `0x4229ea4BaDf01D7517FBf8B7EC83aE6927DB9CE2`，每輪消耗約 $3–5 testnet USDC 手續費；`faucet-status` 查餘額，低於 ~280 時從 9760 testnet UI 補） |
| 3 瀏覽器 | 起本機 stack（見下）→ `cd web && npm run test:e2e`（含 `wallet-onboarding.spec.ts`，需 `E2E_WALLET_PK_FILE`） | 公開頁零 console error／EN 無中文殘留、注入錢包走完精靈（approveAgent／approveBuilderFee 真上 testnet、pending 落地） | 同上＋Node |
| 4 正式機 | `uv run python -m scripts.filet_regression_check --http --ssh` | 67 條唯讀檢查：路由、公開 API 契約、未授權 401、TLS、`systemctl --failed`、四個 timer 新鮮度、drop-in 有效環境（`FILET_LEADERS_PATH`／`FILET_ACCRUED_HISTORY_PATH`／`FILET_EXPLORE_CACHE_PATH`）、reports 目錄 setgid、交換目錄方向性、機密檔 | SSH 金鑰 |

本機 stack（第 3 層）：
```bash
SCR=<短路徑，例如 /tmp/spark-e2e>; mkdir -p $SCR/keys $SCR/exchange $SCR/state
cp deploy/leaders.json.example $SCR/leaders.json; printf '{"followers": []}\n' > $SCR/followers.json
# ⚠️ keysvc socket 路徑必須短（macOS AF_UNIX 上限 104 字元，太長會 "path too long" → /api/onboard/agent 502）
uv run python -m tests.integration.harness keysvc-serve --sock $SCR/keysvc.sock --keys-dir $SCR/keys &
FILET_API_NETWORK=testnet FILET_BUILDER_ADDR=0xbAC652a5fb611c1bdc3b9d244cc7e0cc03123662 \
FILET_SIWE_DOMAIN=localhost FILET_SIWE_URI=http://localhost:3100 \   # ⚠️ 必須 localhost：session cookie 是 secure=True，Chromium 對 127.0.0.1 不存 Secure cookie
FILET_API_DB=$SCR/api.db FILET_KEYSVC_SOCK=$SCR/keysvc.sock FILET_PENDING_PATH=$SCR/pending.json \
FILET_EXCHANGE_DIR=$SCR/exchange FILET_STATE_BASE=$SCR/state FILET_LEADERS_PATH=$SCR/leaders.json \
FILET_FOLLOWERS=$SCR/followers.json uv run python -m scripts.run_api &
(cd web && NEXT_PUBLIC_SITE_ORIGIN=http://localhost:3100 npm run build && npx next start -p 3100 &)
uv run python -m tests.integration.harness mint-wallet --usdc 150 --pk-file $SCR/wallet.pk   # pk 檔限 scratchpad/短路徑、600
(cd web && E2E_BASE_URL=http://localhost:3100 E2E_WALLET_PK_FILE=$SCR/wallet.pk FILET_PENDING_PATH=$SCR/pending.json npm run test:e2e)
uv run python -m tests.integration.harness sweep-wallet --pk-file $SCR/wallet.pk   # 掃回水龍頭並刪 pk 檔
```

判定：四層全綠才算通過；第 2、3 層 skip 不等於通過（缺水龍頭就是沒驗）。

---

## 9. 回滾與日誌

### 9.1 日誌指令表

| 目的 | 指令 |
|---|---|
| key-service 即時日誌 | `sudo journalctl -u filet-keysvc -f` |
| Public API 即時日誌 | `sudo journalctl -u filet-api -f` |
| dashboard 即時日誌 | `sudo journalctl -u filet-dashboard -f` |
| 單一 follower 日誌 | `sudo journalctl -u filet-follower@<account_id> -f` |
| 全部 follower 最近錯誤 | `sudo journalctl -u 'filet-follower@*' -p err --since today` |
| nginx access/error | `sudo tail -f /var/log/nginx/{access,error}.log` |
| 服務啟動失敗的完整原因 | `sudo systemctl status <unit> --no-pager -l` |
| 兩個 timer 的排程狀態 | `systemctl list-timers 'filet-*' --all --no-pager` |
| ⭐ 績效序列近日執行結果（漏跑＝資料永久缺，見 §5.7） | `sudo journalctl -u filet-perf-series --since '3 days ago' --no-pager` |
| leaderboard 快照近日執行結果 | `sudo journalctl -u filet-leaderboard --since '3 days ago' --no-pager` |
| 任何進入 failed 的 unit（含 timer） | `systemctl list-units 'filet-*' --state=failed --no-pager` |

### 9.2 服務重啟順序

正常重啟（例如拉新版本後）依賴順序由上到下：

```bash
sudo systemctl restart filet-keysvc.service
sudo systemctl status filet-keysvc.service --no-pager   # 確認 active 再往下
sudo systemctl restart filet-api.service
sudo systemctl status filet-api.service --no-pager
sudo systemctl restart filet-dashboard.service
sudo systemctl status filet-dashboard.service --no-pager
# follower 一律用既有腳本滾動重啟（單一失敗不中止其餘）：
/opt/filet/spark/deploy/reload_follower.sh
```

> 部署「代理授權到期與續簽」那一版時，重啟順序是 keysvc → api → follower → 前端（dashboard 最後），
> 與上面不同，理由與部署前檢查見 §5.8m 第 5 節。

> ⚠️ **`reload_follower.sh` 的執行位元**（2026-07-19 實機重新部署發現）：repo 內原本是
> `644`，直接呼叫會得到 `Permission denied`／`command not found`。已在 repo 裡 `chmod +x`
> 成 `755`（git 記錄了模式變更：`old mode 100644` → `new mode 100755`），§3.2 的
> `rsync -a` 會保留權限位元，所以新部署的機器拿到的就是可執行的版本。
>
> 選 `chmod +x` 而不是把這行改成 `sudo bash <path>`，理由是**後者會改變 sudo 的語意**：
> 這支腳本內部是**逐個 unit** 跑 `sudo systemctl restart`（它的檔頭寫明「需求：執行者對
> `systemctl restart filet-follower@*` 有 sudo NOPASSWD」）。整支用 `sudo bash` 跑等於
> 讓整個迴圈以 root 執行，套用的是 root 的權限而非操作者的 NOPASSWD 規則，違背腳本
> 原本「最小權限、只放行這一種 restart」的設計。
>
> **舊機器上驗證**（重新部署前這台機器的檔案可能還是 644）：
>
> ```bash
> ls -l /opt/filet/spark/deploy/reload_follower.sh   # 預期：-rwxr-xr-x
> # 若仍是 -rw-r--r--：重跑 §3.2 的 rsync 就會帶上新模式；急用時的一次性補救：
> sudo chmod +x /opt/filet/spark/deploy/reload_follower.sh
> ```

### 9.3 回滾（2026-07-19 實機重新部署發現：**全節重寫**）

> 🛑 **舊版本節的 `cd /opt/filet/spark && git checkout ...` 已經失效，不要照做。**
> 伺服器上**沒有 git repo**（`/opt/filet/spark/.git` 不存在，實機已確認；成因與「為什麼
> 這是刻意的」見 §3.2）。在伺服器上跑 `git log`／`git checkout` 只會得到
> `fatal: not a git repository`。
>
> **新模型：回滾由操作者本機驅動，伺服器只是被同步的目標。**
> 回滾 ＝ 本機 `git checkout <舊 commit>` → 重跑 §3.2 的 rsync → 重跑 §5.1a 的 unit 還原
> → 依 §9.2 重啟。與一次正常部署走的是**同一條路徑**，只是本機停在舊 commit 上——
> 這正是它可靠的原因：回滾不是一條平時沒人走、真的要用時才發現壞掉的獨立程序。

#### 步驟 0：先確認「現在部署的是哪一版」與「要回滾到哪一版」

```bash
# ── 現在是哪一版：讀伺服器上的版本標記檔（§3.2 最後一步寫的）──
ssh -i <金鑰路徑> ubuntu@FILET_LIGHTSAIL_IP_PLACEHOLDER 'cat /opt/filet/spark/DEPLOYED_VERSION'
# 預期：commit= / describe= / deployed_at_utc= / deployed_by= 四行
# ⚠️ 檔案不存在＝上一次部署沒跑 §3.2 最後一步（或跑到一半失敗）。此時無法從機器上
#    確定版本，只能靠部署紀錄回推——不要用猜的 commit 回滾。
```

```bash
# ── 要回滾到哪一版：在**本機**看 git 歷史（伺服器沒有 git，只有本機有）──
cd /Users/jim/projects/spark
git log --oneline -10
# 用上面 DEPLOYED_VERSION 的 commit= 對照，確認目前線上版本在歷史上的位置，
# 再挑「上一個已知良好」的 commit。
git log --oneline -1 <目前線上的 commit>   # 驗收：這個 commit 在本機確實存在
```

#### 步驟 1：本機切到要回滾的 commit

```bash
cd /Users/jim/projects/spark
git status --porcelain          # ⚠️ 必須是空的——有未 commit 的改動會被一起推上正式機
git checkout <要回滾到的 commit>
git describe --always --dirty   # 驗收：印出的短 hash 就是等一下會部署上去的版本
```

> 回滾結束、線上恢復之後，本機記得 `git checkout feat/m2-frontend`（或原本的分支）切回來，
> 不然下一次部署會從 detached HEAD 推出去。

#### 步驟 2：重跑 §3.2 的 rsync（兩段都要）

回 **§3.2 從頭到尾整節跑一遍**（本機→`/tmp/spark-sync/` 的 rsync、伺服器→`/opt/filet/spark/`
的 rsync、`chown ubuntu` → `uv sync` → `chown -R root:root` 收尾）。回滾是重新部署，
**不要只挑 rsync 那兩段跑**——尤其別漏掉重新部署專屬的
`sudo chown -R ubuntu:ubuntu .venv uv.lock` 那一行，漏了 `uv sync` 會 Permission denied。

- `--delete` 會把新版本多出來的檔案清掉，這正是回滾要的效果。
- `--exclude var` 保護 leader 白名單（§5.5）不被回滾波及——白名單是營運資料不是程式碼。
- **依賴可能降版**：`uv sync` 會依回滾後的 `pyproject.toml` 重新解析。
- 前端要一起回滾：回滾後的 `web/` 原始碼（上面 rsync 已還原）再跑 §4.2 的 `web_build_swap.sh` 即可
  （它會 build 回滾後的原始碼並換入）。**注意這一步 rsync 之後 `web/.next-prev` 已被 `--delete` 清掉，所以 `--rollback` 在這裡不適用**；
  `--rollback`（§4.2）只用於「新版剛由腳本換入、尚未跑過下一次 §3.2」的情形（以它的前置檢查為準），其餘一律重 build。
  `package-lock.json` 也被回滾時，先依 §4.2「`package-lock.json` 有變動時」重裝依賴。

#### 步驟 3：重跑 §5.1a 的 unit 還原（**最容易漏、漏了會靜默壞掉**）

回滾的 rsync 一樣會覆蓋 `/opt/filet/spark/deploy/` 下的 unit 檔。只要這次回滾**有重跑
§5.1 的 `cp`**（unit 檔在兩版之間有差異時就必須重跑），就會清掉 `/etc/systemd/system/`
裡那 6 個實際值——照 **§5.1a 步驟 1→4** 走一遍（備份、覆蓋、還原 6 個值、`daemon-reload` 與驗證）。

> 兩版之間 unit 檔沒有任何差異時，可以整個跳過 §5.1／§5.1a——但**要先確認**：
> 本機 `git diff <舊commit> <目前線上commit> -- deploy/` 沒有輸出才算確認。

#### 步驟 4：重寫版本標記檔

回滾也是一次部署，**標記檔必須跟著回滾**，否則下一個人讀到的是錯的版本號。
照 §3.2 最後一步那段 `printf ... | ssh ... sudo tee` 再跑一次（此時本機 HEAD 已在舊 commit 上，
算出來的就是回滾後的版本）。

#### 步驟 5：依 §9.2 順序重啟

```bash
sudo systemctl restart filet-keysvc.service
sudo systemctl status filet-keysvc.service --no-pager   # 確認 active 再往下
sudo systemctl restart filet-api.service
sudo systemctl status filet-api.service --no-pager
sudo systemctl restart filet-dashboard.service
sudo systemctl status filet-dashboard.service --no-pager
/opt/filet/spark/deploy/reload_follower.sh
```

#### 步驟 6（僅在本次部署也改過 nginx 設定時）

```bash
# 先備份現行設定，再換回舊版設定檔
sudo cp /etc/nginx/sites-available/filet /etc/nginx/sites-available/filet.bak-$(date +%F)
# 換回舊版設定檔後：
sudo nginx -t && sudo systemctl reload nginx
```

> ⚠️ 別直接從 repo `cp nginx-filet.conf` 蓋回去——那會清掉網域代換與 certbot 寫進去的
> 憑證路徑（同 §5.1a 步驟 5 的警告）。

#### ⚠️⚠️ 回滾**不會**回滾資料——這是本節最重要的一段

回滾只換程式碼。以下全部**維持在新版本留下的狀態**，不會跟著倒退：

| 資料 | 為什麼不動 |
|---|---|
| `/etc/filet/keys`（agent key） | 非託管信任鏈的一部分；回滾程式碼不等於回滾金鑰狀態 |
| `/var/lib/filet-api`（`api.db`、`pending.json`） | 使用者 onboarding 進度，不在 rsync 範圍內 |
| `/opt/filet/spark/var/`（leaders.json、manifest） | 被兩段 rsync 的 `--exclude var` 保護 |
| `/opt/filet/state/<account_id>`（ARM 檔、equity 樣本、帳本、`alerts.log`） | 狀態根不在 repo 路徑下，rsync 完全碰不到 |
| `/var/lib/filet-exchange`（換 leader 交換目錄、心跳） | 同上，不在同步範圍 |

**因此：如果被回滾掉的那一版曾經升級過任何資料格式（DB schema、manifest 欄位、帳本行格式、
心跳 JSON 欄位），舊程式碼會讀到「比它新」的資料。** 這類不相容可能是大聲的（起不來、
fail-fast），也可能是安靜的（欄位讀不到→當成預設值→面板顯示錯誤狀態）。

回滾**之前**必須先回答：**這兩版之間有沒有動過資料格式？**

```bash
# 在本機比對兩版之間有沒有碰到會寫資料的模組（回滾前必看）
cd /Users/jim/projects/spark
git diff --stat <要回滾到的 commit> <目前線上的 commit> -- \
  src/spark/publicapi/ src/spark/filet/ src/spark/copytrade/
```

有輸出就逐一看 diff 判斷是否含格式變更；**判不準就不要自行回滾，先問使用者**——
資料格式不相容造成的損壞，往往比原本要回滾的那個 bug 更難救。

---

## 附錄 A：部署日需使用者決策的點（本 runbook 無法代為決定）

1. **`FILET_DOMAIN_PLACEHOLDER` 實際網域**：需先有網域並把 DNS A 記錄指到 Lightsail 靜態 IP，
   本文件才能跑 certbot 那一步。
2. **`FILET_BUILDER_ADDR_PLACEHOLDER`**：我方 builder 錢包地址——這是收 builder fee 的地址，
   不是隨便填的測試值，需與 onboarding 流程要核准的鏈上帳戶一致。
3. **`FILET_ADMIN_ADDRESSES_PLACEHOLDER`**：admin 白名單地址——誰能看 `/admin/pending`，需你
   指定至少一個地址。
4. **repo 取得方式**：**已於 2026-07-19 更新**——repo 已有私有 remote
   （`git@github.com:jimlai1005/Spark.git`），但本次部署刻意不在伺服器上用 `git clone`
   （避免把 GitHub 存取憑證放上伺服器），改採 **rsync 推碼**（見 §3.2），伺服器端全程
   不需要任何 GitHub 存取權限。若之後想改回 `git clone` 流程，需額外在伺服器建 deploy key
   並鎖唯讀權限——不是目前採用的方式，此點不再是待決策項。
5. **§7 環境變數檔改用 `EnvironmentFile`**：屬於「值得做但非本次紅線允許動手」的加固——
   是否要在部署日順手做，由你決定（步驟已寫在 §7）。
6. **certbot 續期失敗的告警管道**：本文件只確認 `certbot.timer` 存在，沒有另外接告警
   （例如憑證到期前 N 天發 Telegram）。若要接，需決定告警管道與門檻，超出本次三檔案範圍。

## 附錄 B：首次部署後記錄

> `uv.lock` 是 gitignored（repo 慣例，見 `.gitignore`），所以「這次部署實際解出哪些版本」
> 只存在於部署機器上，不會自動留痕。**首次部署完成後，把 `uv sync` 實際解出的版本貼在這裡**，
> 之後任何一次重新 `uv sync`（例如換機器、換磁碟）都能對照，避免依賴漂移是排查困難的第一步。

**2026-07-19 首次實機部署（Lightsail，Ubuntu 22.04.5）實測版本：**

```
fastapi                  0.139.2
uvicorn                  0.51.0
eth-account               0.13.7
hyperliquid-python-sdk    0.24.0
pydantic                  2.13.4
Node.js                   20（LTS，見 §4.1）
nginx                     1.18（Ubuntu 22.04 內建，非 1.25+——見 deploy/nginx-filet.conf 的
                          http2 語法註解，這是 Bug 2 的根因）
```

**2026-09-02 上線前最終回歸部署記錄（commit `82bc8bb`，05:09 UTC）：**

- 部署內容：I-27～I-31 修復（見 issue log 第九批）＋四層回歸測試基建。流程照 §3.2 rsync 兩段
  → `uv sync`（依賴無變動）→ chown root → §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app`
  build → §9.2 restart `filet-api`、`filet-dashboard`、`reload_follower.sh`（keysvc 程式未變更，未重啟）
  → `DEPLOYED_VERSION`。unit 檔未覆蓋（api 用 drop-in：`leaders-path.conf`／`accrued-history.conf`／
  `explore-cache.conf`；daily-report 主檔與 repo 相同）。
- 驗證：`filet_regression_check --http --ssh` 66/66 PASS；`systemctl --failed` 空；API journal
  零 Traceback；`/explore` 重啟後直接 25 rows（磁碟快取生效，不再冷建空榜）；sitemap host
  `trade.filet.app`；路由量 157,455。
- testnet 回歸水龍頭：`0x4229ea4BaDf01D7517FBf8B7EC83aE6927DB9CE2`（Keychain `spark/filet-testnet-faucet:main`），
  部署當下餘額約 268 USDC（perp 266.8＋spot 1.9）；每輪第 2＋3 層回歸約耗 $3–5，低於 ~280 前
  從 9760 的 testnet UI 補 300。

**2026-09-02 追加部署（commit `e6cc2c9`，05:2x UTC，裁決 B）：** `/leaderboard` 改 `next.config.ts`
`redirects()` 伺服器層 308 → `/explore`；只 rsync＋web rebuild＋restart `filet-dashboard`（API／引擎
程式未變更，未重啟）。驗證：`curl -I https://trade.filet.app/leaderboard` → 308 Location `/explore`；
regression_check `--http` 43/43；`systemctl --failed` 空。裁決 A（真實入金不計入 Send）不改程式，
理由見 `docs/superpowers/research/2026-09-02-golive-regression-report.md` §5.4。

**2026-09-02 追加部署（commit `2344157`，13:53 UTC，`/contact` 聯絡頁）：** 流程照 §3.2 rsync 兩段
→ `uv sync`（依賴無變動，uv.lock mtime 仍為 07-17）→ chown root → §4.2 `npm ci`＋
`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → restart `filet-api`、`filet-dashboard`
（keysvc／follower 程式未變更，未重啟）。憑證：`/etc/filet/contact.env` 0640 root:filet-api ＋
drop-in `contact-env.conf`（§5.8b）。驗證：`curl https://trade.filet.app/contact` 200；sitemap 含
`/contact`；`POST /api/public/contact` 空 body 422、真實送出 `{"ok":true}`（測試信主旨
「[Filet 聯絡表單] Filet 部署驗證」）；`systemctl --failed` 空。

**2026-09-02 追加部署（commit `4281d06`，14:36 UTC，`/contact` 照設計稿重做）：** 使用者退版——第一版
照錯參考圖。改為雙欄版（主題 chip／Email／錢包自動帶入／訊息計數），API 欄位改 `topic/email/wallet/message`
（**無 name**），回應 `{"ok":true,"ticket":"FLT-XXXX-XXXX"}`，主旨 `[FLT-…] Filet 聯絡表單：<主題>`，
security 主題另送 TG critical。流程同上一筆（rsync → uv sync → chown → build → restart api＋dashboard）。
驗證：頁面 200 且含新版文案；舊欄位契約 `{"topic":"nope",…}` → 422「請選擇主題」；真實送出
（topic=other＋錢包）→ `{"ok":true,"ticket":"FLT-UL6X-KAU7"}`；`systemctl --failed` 空。

**2026-09-02 追加部署（commit `f5b254e`，15:48 UTC，`/contact` 對齊設計稿 R3-01～R3-08）：** 這次先用
DesignSync 讀到設計稿本體（`docs/superpowers/research/2026-09-02-contact-design-r3*.{html,txt}`）、plan 經使用者
確認後才派 haiku。內容：工單改 `FLT-YYMM-NNNN` 月份流水並落 sqlite 新表 `contact_tickets`（`/var/lib/filet-api/api.db`，
`CREATE TABLE IF NOT EXISTS` 於 API 啟動自建，無需人工 migration）；每筆推 TG（📩 編號｜主題＋前 200 字，
security 走 critical 🚨 URGENT）；限流改 IP 5/小時＋email 10/日；**DB＋TG 即送出成功**，Email 失敗只告警
（`mailed=0`）；honeypot 命中仍寄但標 🤖 疑似機器人（`bot=1`）；設定頁底部「需要協助？」入口；全站移除信箱字串。
流程同上（rsync → uv sync → chown → build → restart api＋dashboard）。驗證：`.tables` 含 `contact_tickets`；
舊契約探針 422「請選擇主題」；真實送出 → `{"ok":true,"ticket":"FLT-2609-0001"}`，DB 列 `mailed=1, bot=0`，
`client_ip` 為真實 IPv6（proxy header 生效）；journal 無「TG 通知未送達」警告；`systemctl --failed` 空。
工單查詢：`sudo /opt/filet/spark/.venv/bin/python -c "import sqlite3;print(sqlite3.connect('/var/lib/filet-api/api.db').execute('select ticket,topic,email,mailed,bot,created_at from contact_tickets order by created_at desc limit 20').fetchall())"`。

**2026-09-05 部署（commit `a1b0a88`，02:20 UTC，探索清單／交易員詳情指標統一＋探索頁互動）：** plan
`docs/superpowers/plans/2026-09-04-explore-trader-pnl-metrics.md`（Task 0–12，兩輪 opus 審查）。內容：兩頁績效數字改由
`src/spark/filet/trader_stats.py` 單一來源（損益改 **金額**＝HL pnlHistory 末值；回撤改權益指數＋三道閘門
`flow_dominated_interval`／`too_many_skipped_intervals`／`no_funded_interval`，算不出顯示「—」；成交統計改 Hyperbot 定義：
distinct 訂單／部位歸零生命週期／生命週期勝率／Σ closedPnl，與 Hyperbot 逐位對帳一致）；詳情頁四窗切換、比率型指標逐窗；
`/api/public/explore` 加 `sort`／`order`；探索頁 filter／排序狀態進 URL query、地址與「查看」新分頁開詳情；`leader_perf`
閘門連帶保護 dashboard／策略頁。**`EXPLORE_INDEX_VERSION` 2→3**：為免重啟後 `/explore` 冷建 15 分鐘，先把本機用
300 池建好的 v3 快照 `install -o filet-api -g filet-api -m 644` 到 `/var/lib/filet-api/explore_index.json`（舊 v2 備份
`explore_index.json.bak-v2-20260905`），重啟即有 300 筆。流程照 §3.2 rsync 兩段 → `uv sync`（依賴無變動，uv.lock mtime
仍 07-17）→ chown root（非 root 檔 4＝.venv symlink 例外）→ §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app`
build → restart `filet-api`、`filet-dashboard`（keysvc／follower 程式未變未重啟；`leaderboard.py`／`perf_series.py` 有 import
`leader_perf` 但為 oneshot timer，下次執行自帶新碼）→ `DEPLOYED_VERSION`。驗證：`filet_regression_check --http --ssh` 67/67
PASS；`systemctl --failed` 空；API journal 零 Traceback；`/explore` 重啟後 `building:false, scanned 300`；`sort=max_dd`
回撤最小者在前；`sort=foo` 422；`/traders/0x6648…` 30D 損益 33,055.26／訂單 221／平倉 27／勝率 55.56%（與 Hyperbot 一致）。
新增 env `EXPLORE_FILLS_MAX_PAGES`（預設 3，探索與詳情共用）；待裁決：`min_fills` 200 改以訂單數比對後實質收緊（300 池只 27–88 檔過）。

**2026-09-07 部署（commit `03a73d7`，17:27 UTC，owner_close 生命週期收尾＋header CTA「連接錢包」）：** plan
`docs/superpowers/plans/2026-09-07-owner-close-lifecycle.md`（Task 1–12，四輪 opus 審查）。內容：(1) 用戶「平倉並撤銷」
收尾完成後引擎發一則 critical 即 exit 0（`CycleReport.halt_engine`；殘留暴險明列於訊息、由用戶自行收尾），不再每 15 分鐘
重送 tripped 告警；(2) 重新跟單全自動：用戶重新選 leader 簽章 → `leaders_select` 見 result 標記 completed 視同新客戶補寫
pending → watcher 對「已在 manifest＋終態 ARM＋簽章晚於 tripped_at」的帳號歸檔 ARM/peak/samples 到
`owner_close_archive/`、清舊請求（只刪簽在 tripped_at 之前的）與 result 標記、`systemctl start`；引擎啟動提示歸檔歷史；
(3) 引擎端結構性閘門：`CloseAllApplier.consume` 跳過已記 completed 或簽在上次 owner_close 之前的請求（仍在時效內被跳過
→ critical）；(4) dashboard 心跳過期時以 result 標記判 halted；完成指引卡補重新跟單方式；(5) header CTA
「登入」→「連接錢包」（b521ea4）＋ 09-05 未提交的統計卡片防折行 CSS（d72929c）。本節「owner 收尾後」已改寫。流程照 §3.2
rsync 兩段 → `uv sync` 略過（pyproject/uv.lock 無變動）→ chown root → §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app`
build → restart `filet-api`、`filet-dashboard`（keysvc／follower 未重啟；watcher 為每分鐘新進程自動用新碼）→ `DEPLOYED_VERSION`。
⚠️ 本次誤用無差別 `chown -R root:root /opt/filet/spark`（未照 §3.2 的 `find -prune var` 版本）→ `var/filet/reports` 與
`builder_accrued_snapshot.json` 被收成 root，regression 3 紅（reports owner、API 讀不到 accrued 歷史、stats routed_volume null）；
照 §5.8a 步驟 0 還原（`chown -R filet-engine:filet-api reports`＋`chmod 2750`＋snapshot `chown filet-engine:filet-engine`）後
`filet_regression_check --http --ssh` 67/67 PASS；`systemctl --failed` 空；API journal 零 Traceback；首頁 CTA 三處「連接錢包」；
`/api/public/stats` routed_volume 175,534。既有 fbac652 錢包：09-07 07:31 UTC owner_close 完成後 unit 已人工
`disable --now`，ARM 終態仍在檔——用戶重新選 leader 時新路徑自動處理，無需人工。

**2026-09-19 部署（commit `3367519`，11:14 UTC，推薦碼 opt-in）：** plan
`docs/superpowers/plans/2026-09-19-referral-optin.md`（Task 1–9，opus 審查 PASS＋3 Warning 修正）。內容：用戶可選簽署
（personal_sign，第五個域分隔字面量 `Filet: set Hyperliquid referral code`）→ API 落 `referral_optin.json` → 引擎每輪
`run_cycle` 前冪等送 `setReferrer`（L1 action，agent 可簽；testnet 實測已交易錢包仍可設）→ 重查鏈上驗證；watcher 代入
`COPY_REFERRAL_CODE`（`GENERATED_KEYS`）；前端 onboarding 費用頁＋設定頁卡片、條款／風險頁揭露。上線前 testnet 劇本
S1–S13＋S7b 14/14 PASS（S9 引擎第一輪後 `referredBy.code == HYPERLIQUID`）。流程照 §3.2 rsync 兩段 → `uv sync` 略過
（依賴無變動，uv.lock mtime 仍 07-17）→ `find -prune var` chown root（非 root 檔 0）→ §4.2 `npm ci`＋
`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → §5.8d：`/etc/filet/referral.env`（`FILET_REFERRAL_CODE=JIMLAI1005`，
主網 `referrerState.stage == ready`）；**filet-api 走 drop-in** `filet-api.service.d/referral-env.conf`（這台機器的
`EnvironmentFile` 全在 drop-in，主檔沒有可 `sed -a` 的錨行——§5.8d (b) 的主檔加行寫法在此機不適用）；
`filet-auto-activate.service` 主檔加行（unit 備份 `/etc/filet/unit-backups/2026-09-19-111146/`）→ `daemon-reload` →
restart `filet-api`、`filet-dashboard`（keysvc／follower 未重啟；既有 fb8c353 引擎 env 無 `COPY_REFERRAL_CODE`，行為不變）
→ `DEPLOYED_VERSION`。驗證：`/proc/<api pid>/environ` 含 `FILET_REFERRAL_CODE=JIMLAI1005`（⚠️ `systemctl show -p Environment`
**不會列** EnvironmentFile 載入的值，要看 `-p EnvironmentFiles` 或進程 environ）；`filet_regression_check --http --ssh`
67/67 PASS；`systemctl --failed` 空；API journal 零 Traceback；`/terms`、`/risk` 已見推薦碼段落；`/api/me/referral` 未登入 401。

**2026-09-19 部署（commit `b9e5649`，14:41 UTC，推薦碼區塊位置＋兩鈕互鎖，純前端）：** plan
`docs/superpowers/plans/2026-09-19-referral-card-placement.md`（Task 1 opus 審查 PASS、Task 2 使用者追加）。內容：onboarding
step 4 的「推薦碼（選填）」原為獨立卡片掛在「確認並開始跟單」之後（主按鈕成功即導頁，使用者實際看不到），搬進主卡片、
勾選框之後、主按鈕之前；推薦碼簽署中與主按鈕簽署中互相停用，避免同時排入兩個錢包簽章。流程照 §3.2 rsync 兩段 →
`uv sync` 略過（Python 無變動，uv.lock mtime 仍 07-17）→ `find -prune var` chown root（非 root 檔 0）→ §4.2 `npm ci`＋
`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → **只 restart `filet-dashboard`**（api／keysvc／follower 未動，
unit 檔未動）→ `DEPLOYED_VERSION`。驗證：本機四項全綠（`npm test` 716、`pytest` 2927、ruff、build）；正式機
`filet_regression_check --http --ssh` 67/67 PASS；`systemctl --failed` 空；dashboard journal `Ready in 831ms`；
`.next/static/chunks` 含 `referral-optin`；`/`、`/onboarding` 200。回歸第 2、3 層（testnet E2E／瀏覽器）**未跑**：本次無後端與簽章流程改動，屬刻意略過。

**2026-09-20 部署（commit `4295ece`，04:09 UTC，Explore 限流重構 P0＋P1 ＋ dashboard 四修）：** plan
`docs/superpowers/plans/2026-09-20-explore-rate-limit-refactor.md`（spec 同日 specs/；兩輪 opus 審查，Task 1.5／1.6 修正後「可部署」）。
事故：2026-09-19 12:38 UTC 使用者開 dashboard 全空＋「引擎狀態讀取失敗」——根因是探索榜 300 池請求觸發重建（0.7s/請求節流，
但 HL 按權重計費、fills 一頁 120）把同 IP 額度燒到 429，dashboard／onboard 一起失效；另有 `signal_source_ok` 只認 `ok`
不認 `no_action` 的獨立 bug。內容：(P0) `GET /api/public/explore` 不再觸發重建、只讀磁碟快照；訊號來源判定接受 `no_action`；
sync 快取不釘 error；HL 4xx/5xx 全域轉 502；文案改「鏈上資料讀取失敗」。(P1) `hl_budget.WeightLimiter` 滑動視窗權重帳
（全域 900／explore 300，fills 預留 120 後依實際筆數結算）；`HLGateway` 每次嘗試先預留、429 回報；額度不足經全域 handler 502、
不進任何快取；`/api/ops/health` 新增 `hl_budget`／`explore_index`。**新 drop-in** `filet-api.service.d/hl-budget.conf`
（`FILET_HL_GLOBAL_WEIGHT_CAP=900`、`FILET_HL_EXPLORE_WEIGHT_CAP=300`；`config.py` 有預設，缺檔不會拒啟）。流程照 §3.2 rsync 兩段 →
`uv sync` 略過（pyproject 無變動，uv.lock mtime 仍 07-17）→ `.venv/bin/python -c "import spark.publicapi.hl_budget"` OK → §4.2
`npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → chown root（非 root 檔 0、var 未動）→ drop-in → `daemon-reload` →
restart `filet-api`＋`filet-dashboard`（keysvc／follower 未動，unit 主檔未動）→ `DEPLOYED_VERSION`。驗證：本機 pytest 2973、vitest 716、
ruff；正式機 `systemctl --failed` 空、`systemctl show filet-api` 兩個 cap 生效、journal 無 Traceback、`filet_regression_check --http --ssh`
67/67 PASS；**20 次 `/api/public/explore` 請求後 journal 零上游／重建行**（事故路徑已關）。
⚠️ **已知過渡狀態（D8）**：探索榜凍結在 2026-09-19T15:00 快照（299 列）直到 P3 背景排程上線；快照年齡看 `/api/ops/health.explore_index`。
follower 引擎與三個 timer 不經限流（全域 900 留 300 給它們）。

**2026-09-20 第二次部署（commit `8ead8e8`，14:20 UTC，Explore 背景刷新 P2–P5）：** 同一份 plan（Task 2.1–5.2；opus 四輪審查＋一輪小審，
Task 3.5／3.6／3.7／3.8 修正後「可部署」；本機主網實跑報告 `docs/superpowers/research/2026-09-20-explore-refresh-observation.md`）。
內容：SQLite `explore.db`（候選／endpoint 快取／fills／同步游標／工作佇列）、進程內 `explore-scheduler` thread 逐 job 抓 state／portfolio／
ledger／一頁 fills（explore 子預算 300/分鐘）、publisher 每分鐘合成榜單（當時有換版門檻：80% 候選有 portfolio，且 compose 輸出非空——**P6 已於 2026-09-21 取消**，見下一條；
每次覆寫前留 `.prev`／`.daily`、首次 v3→v4 留 `.v3.bak`）、詳情頁池內地址讀本地、舊 `build_sync` 路徑刪除、前端 `fills_coverage`。
流程照 §3.2 rsync 兩段 → `uv sync` 略過（pyproject 無變動）→ import 檢查 → §4.2 build → chown root → `cp` 快照為
`explore_index.json.pre-refresh.bak` → 新 drop-in `explore-refresh.conf`（§5.8e，先 `EXPLORE_UPSTREAM_REFRESH=0`）→ `daemon-reload` →
restart `filet-api`＋`filet-dashboard` → 驗證（failed 0、`explore.db*` 三檔 `filet-api` 0600、探索頁仍 19 列且列含 `as_of`、無 thread）
→ `DEPLOYED_VERSION` → `filet_regression_check --http --ssh` 67/67 PASS → **改 `EXPLORE_UPSTREAM_REFRESH=1` 重啟**（14:21 UTC）→
90 秒後：候選 300、endpoint 快取 36、`發布門檻擋下（第 1 次，in:0/300）`、快照未動、零 Traceback／429。
⚠️ Python 3.11 的 thread 名不會寫進 OS，`ps -T` 看不到 `explore-scheduler`；判斷它在跑要看 `explore.db` 成長或 `/api/ops/health.explore_refresh`。
冷啟動觀測：每 10 分鐘看 failed／Traceback／429／門檻／portfolio 覆蓋數／快照 mtime／`.v3.bak`，直到第一次換版（預期 50–65 分鐘）。
→ 15:11 UTC **主線程主動關 flag**（portfolio 218/300，尚未換版）：發現成交回補未完成＝0 筆＝落榜，首次換版會把公開榜砍到個位數；
使用者裁決 P6（不用門檻掩蓋資料語義）。

**2026-09-20 第三次部署（commit `5e2ec8e`，16:42 UTC，P6 資料語義修正）：**<!-- 2026-09-21 校正：原誤寫 09-21，DEPLOYED_VERSION 記錄 2026-09-20T16:42:42Z --> plan P6（D12–D16、契約 A–D；Task 6.1–6.8；opus 三輪審查）。
內容：取消發布門檻（來源故障保留舊版、有效空結果正常發布、單址 enrich 例外出列 pending/enrich_error）；資格三態
`eligible|pending|ineligible`（`classify`；未知≠0；已知不合格優先）；coverage≠complete 的成交衍生欄位在 `to_dict` 一律 null／coins []／無
concentrated；v3 遷移列 `order_count_30d`=0、`fills_truncated`=True、帶預設門檻分類；後端分組→排序（次鍵 address）→分頁；`eligibility=eligible`
查詢；前端分組、待確認不給名次、分析待完成、僅合格切換、null 不轉 0、總數含待確認；觀測 `wait_ms`／`http`／`dashboard_latency`／
`follower_budget_note`。流程：rsync 兩段 → import → build → chown → flag 仍 0 restart → 驗證公開榜與本機整合一致（嚴格 0/122/177、預設 0/287/12、
遮罩生效）→ `DEPLOYED_VERSION` → `filet_regression_check` 67/67 → **flag 改 1**（16:43）→ 16:44 首次發布（`.v3.bak`／`.daily` 產生）、16:45 第二次
（`.prev`）；公開榜合格 2／待確認 288／不合格 10、coverage backfilling 293／complete 7；零 Traceback／429／來源故障。
之後每 5 分鐘觀測 pending 轉換與 `as_of`；**24 小時觀測期自 16:45 UTC 起算**；Explore 預算維持 300 不動；follower 引擎限流關係仍未結案。
→ 2026-09-20 19:13 UTC 觀測發現 O-1：fills 類別級飢餓（一小時 0 頁；嚴格優先級＋沒有為 120 權重的大請求保留額度）。使用者裁決立即修（7.4），觀測期重新起算。

**2026-09-21 第四次部署（commit `7db0720`，01:11 UTC，Task 7.4a/b/c＋7.1／7.2）：** 限流器父子 scope（explore 300 為父；有 fills 待處理時基礎
類別走 explore_base ≤180、fills 走 explore_fills 保留 120）；週期 state 30 分鐘、portfolio／ledger 2 小時；首 tick 重排逾期超過一個週期的基礎 job；
類別感知領工（偏好類別領不到同 tick 改領另一類）；等待加權（每 10 分鐘升一級）；`BudgetExhausted` 保留原到期時間；health `explore_budget_note`／
`explore_refresh.fills_pages_total`；另含 7.1（`fills_coverage.synced_through`／`last_success_at`）與 7.2（策略頁／詳情頁 null 不轉 0）。
新 drop-in 兩行：`FILET_HL_EXPLORE_BASE_WEIGHT_CAP=180`、`FILET_HL_EXPLORE_FILLS_WEIGHT_CAP=120`；快照備份 `explore_index.json.pre-74.bak`。
流程：rsync 兩段 → import → build → chown → flag 0 restart → 驗證（公開榜不變）→ `DEPLOYED_VERSION` → 回歸 PASS → **flag 1**（01:12）→ 100 秒：
重排 `{state:0, portfolio:0, ledger:0}`（無逾期超過一個週期者，屬正常）、fills_sync 2 筆更新、fills 列 14,247→17,390、publisher 01:13 發布、零 Traceback／429。
本機 6 分鐘主網實測（部署前）：fills 6 頁／6 分鐘、base ≤174、explore ≤294、零 429。opus 複審可部署（3 Warning 已於 7db0720 修）。
**24 小時觀測期自 2026-09-21 01:12 UTC（台北 9/21 09:12）重新起算，期末 2026-09-22 01:12 UTC（台北 9/22 09:12）**；Explore 預算維持 300；follower 同 IP 缺口仍未結案。觀測結束只移除臨時取樣 cron（`/home/ubuntu/explore-obs`），先把 `samples.jsonl`／`cohort_t0.json` 複製到本機 `docs/superpowers/research/` 保存；`/api/ops/health` 指標與 journal 告警不動。

**2026-09-21 第五次部署（commit `85942cc`，05:54 UTC，Task 7.5＋7.6：complete 判定證據與增量輪正確性）：** 使用者授權（「部署，7.5 7.6都上去」）。
內容：留存門檻命名（`HL_FILLS_RETENTION_LIMIT=10,000`／`RETENTION_SAFETY_THRESHOLD=8,000`）、complete 一律帶 reason（`count_below_retention_threshold`／
`retention_boundary_verified`）、留存邊界探測（每地址至多探到有結論、回應經 `validate_page`、health `explore_refresh.probe` 四計數器）、`fills_sync.params_fp`
（**schema v1→v2 migration**，啟動時自動；`ALTER` 為 DDL 自動提交、兩步各自冪等）、`fills_coverage` 契約加 `window_start`／`window_end`／`params_fp`；7.6 修增量輪
兩個正確性缺陷（滿頁後誤判 noop 停滯；partial 在增量短頁被誤升 complete）——增量輪保留 completeness／reason，reason 語義＝建立該狀態的那次全區間遍歷的證據。
流程：rsync 兩段 → `uv sync` 略過（pyproject 無變動）→ import 檢查（`PARAMS_FP`、`_SCHEMA_VERSION=2`）→ §4.2 build → chown root → **DB 備份**
`sudo python3`（sqlite3 `backup()` API，WAL 下安全）→ `/var/lib/filet-api/explore.db.pre-75.bak`（filet-api 0600）＋快照 `explore_index.json.pre-75.bak`
→ restart `filet-api`＋`filet-dashboard`（flag 維持 1，不做 0→1）→ 8 秒後：schema 2、complete 無 NULL reason（140 列補標）、`params_fp` 舊列 `''`（新輪自癒）、
零 Traceback／429 → `DEPLOYED_VERSION` → `filet_regression_check --http --ssh` 67/67 PASS。⚠️ 重啟當下探測撞 `BudgetExhausted`（explore_fills 保留額度剛被
本輪 fills 用掉）屬預期，記 warning、reason 不變、下輪再探。**觀測期不重新起算**（排程與預算行為不變）。
回退：程式回退照 §9.3；DB 回退＝停 filet-api → `install -o filet-api -g filet-api -m 600 explore.db.pre-75.bak explore.db`（並刪 `-wal`／`-shm`）→ 起服務；舊程式讀 v2 DB 亦可運作（只多一欄）。
→ 7.6 複審（opus）三條 Warning：partial 自 7.6 起成吸收態（7.6 前會被錯誤升回 complete）、探測回空每輪重探、A1 不變量敘述——修法 Task 7.7（partial 每 24h 整窗重掃、`probe_empty` reason、docstring），部署後修正。

**2026-09-21 第六次部署（commit `7150d81`，06:54 UTC，Task 7.7＋7.8：partial 復原、探測延後、noop 重排同源）：** 7.6 複審修正批。內容：`partial` 不做增量、每 24h 整窗重掃
（`PARTIAL_RESCAN_AFTER_MS`）；探測回空落 `count_below_retention_threshold_probe_empty`（每次全區間遍歷至多探到有結論）；探測額度不足 → deferred 佇列、下 tick 領工前補打一個
（health `explore_refresh.probe` 七鍵：total/verified/empty/failed/deferred/deferred_total/dropped）；7.8 修 7.7 複審 Critical——noop 計畫自帶 `next_due_ms`、排程端 `max(next_due, now+jit)`，
任何路徑不得排到過去（7.7 單獨部署會讓 partial 地址在 4h 後把 scheduler 拖成緊迴圈餓死全部 job；7.7 從未單獨上線）。流程：rsync 兩段 → import（`PagePlan` 含 `next_due_ms`）→ web／pyproject 無變動
略過 build 與 `uv sync` → chown root → DB 備份 `explore.db.pre-78.bak` → **只 restart `filet-api`** → 8 秒後 active、零 Traceback → `DEPLOYED_VERSION` → 回歸 67/67。觀測期不重新起算。
部署後盯：journal 不再每分鐘出現「探測失敗 … BudgetExhausted」；`fills_sync.reason` 出現 `…_probe_empty`／`retention_boundary_verified`；`explore_refresh.queue_depth`／`oldest_due_age_s` 不因探測與 fills 頁輪流分保留額度而單調上升（每地址一生至多一次探測，上限 300 次，暫時代價）。
待辦（7.7＋7.8 合併複審 Warning，下一批）：`test_incremental_round_short_page_preserves_partial_reason` 已成空測試（走 invalid_page 分支）；詳情頁按需入列用 `updated_at ≥ 4h` 判斷，partial 地址 24h 內每次詳情頁請求都會把 fills job 拉回 now 換一次 noop（不打上游、不餓死他人）。

**2026-09-22 第七次部署（commit `2048cd0`＝程式 e09cbe3，04:47 UTC，Task 7.9a–7.9e：週期 6h 單一來源、雙軌 scan_id、狀態與工作對帳、輔助份額、退池清理、schema v3）：**
使用者裁決「五項有證據即進入受控部署」——證據：全量 3309 passed（scheduler 三跑無 flaky）、vitest 761；正式機 287 列快照遷移三次（version 回 2、重啟）一致；`repro_rescan`／`repro_79b`／
`rv_churn_backfill2`／`rv_verify_burst` PASS；3 天模擬（fake HL、每分鐘一次 fills 預留、20 個回補中地址掉池 1h 再回池、多頁遍歷）：partial_rescan 3、verify 各恰一次、六 kind 最老到期 < 0.4h、
探測 6%、churn 後無卡住、active 地址 evidence_unknown 0；7.9e 複審「可部署，先修 W1」（已修；W2/W3 小修有守門測試與變異驗證但**未經獨立複審**）。
流程：rsync 兩段 → import（schema 3／period 21600／rescan 86400／mult 7）→ §4.2 build（`publicApi.ts` evidence 型別）→ chown → DB 備份 `explore.db.pre-79.bak`（backup API）＋快照 `.pre-79.bak`
→ drop-in 加 `FILET_EXPLORE_FILLS_PERIOD_S=21600` → 取樣器換 v3（舊版留 `sample.v2.bak.py`，cron 不變）→ restart `filet-api`＋`filet-dashboard` → 12 秒後：schema 3；349 列 `fills_sync` ↔ 349 個 `fills_scan`
（288 done complete／5 done partial／56 running initial 沿用游標）；`evidence_unknown` 163（含退池）；gap 0；`inc_from_ms` NULL 0；job：fills 300／fills_scan 34／fills_verify 131（攤 0.2–47.9h）；
啟動對帳掃除 32 筆退池殘留 job；零 Traceback → `DEPLOYED_VERSION` → 回歸。**觀測門檻**：至少一個完整 6 小時增量週期（見上方第七次部署程序）；臨時 cron 保留到正式採樣接替。
待辦（下一批）：7.9e 複審 W4（D4 死欄位 `ScanTarget.evidence_unknown`／`has_done_verify` 接上或砍掉）、S1 探測在核驗積壓期的服務比例觀測、`test_s3_verify_runs_back_to_back` 收緊、`partial_rescan` 孤兒配對測試。

**2026-09-21 設定變更（無程式碼部署，19:21 UTC 09-20，推薦碼 `JIMLAI1005` → `FILET`）：** 使用者指示換碼並把推薦人錢包改為
Filet Alpha `0xfB9C52f56F03D786AD5D435aa70fe45D80569760`。前置確認：主網 `referral` 端點回 `referrerState.stage == ready`、
`code == FILET`（該錢包 `cumVlm` 70,766，已過建碼門檻）。流程照 §5.8d (f)：`cp -a` 備份 `/etc/filet/referral.env.bak-20260920-192110`
→ 覆寫 `FILET_REFERRAL_CODE=FILET`（644）→ `restart filet-api`（watcher 是 timer oneshot 不重啟；dashboard 不重啟——推薦碼由
`/api/me/referral` 執行期回傳，前端沒有 build 期烘入）。驗證：`/proc/<api pid>/environ` 含 `FILET_REFERRAL_CODE=FILET`；
`systemctl --failed` 空；API journal 零 Traceback；`filet_regression_check --http --ssh` 67/67 PASS。既有 fb8c353 引擎 env 無
`COPY_REFERRAL_CODE`，不受影響。⚠️ 殘留：`/var/lib/filet-exchange/referral_optin.json` 有一筆 2026-09-20 以舊碼簽的記錄
（account `ffb9c5…9760`＝Filet Alpha 自己，鏈上 `referredBy` 已是 `RABBYWALLET`，無 follower unit）；未刪。若該帳號日後啟用引擎，
`referral_apply` 會因記錄碼≠`COPY_REFERRAL_CODE` 發 `referral_code_mismatch` critical（記錄碼比對先於鏈上查詢），請該帳號重簽即可。

**2026-09-29 部署（commit `e4e9b9b`，04:03 UTC，推薦碼簽署鈕改主要按鈕樣式，純前端）：** 使用者裁決「與一般確認簽署同款白字，
讓客戶不會忽略」——onboarding step 4 與設定頁的推薦碼簽署鈕 `btn-secondary`→`btn-primary`，兩檔各一行。⚠️ 當時工作樹另有進行中
session 的未提交改動，**改從乾淨的 `git worktree add --detach <scratch> HEAD` rsync**（stage 1 來源換成該 worktree，其餘照 §3.2），
不從工作樹推，避免把別人的半成品帶上正式機；部署後 `git worktree remove`。前提：正式機 `831e632`→HEAD 之間 `src/` 零差異、只有這兩個前端檔。
流程：rsync 兩段 → `find -prune var` chown root（非 root 檔 4＝.venv symlink 例外）→ §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app`
build → restart `filet-dashboard`（api／keysvc／follower 未重啟）→ `DEPLOYED_VERSION`。驗證：vitest 756；`filet_regression_check --http --ssh`
66/67——唯一 FAIL 是腳本自身 `r.read(65536)` 把 66KB 的 `/api/public/explore` 截斷成假 FAIL（curl 同端點為合法 JSON），修正併入下一筆 71cba96。

**2026-09-29 部署（commit `c1a8a37`，11:41 UTC，移除 Dashboard 保證金警示文案，純前端）：** plan
`docs/superpowers/plans/2026-09-29-remove-margin-warning-copy.md`（builder 實作、reviewer 兩輪：第一輪抓到兩個測試守門漏洞（未登入不打
`/api/me/dashboard` 的斷言隨 pill 測試被刪；可用保證金數字 span 用位置定位會漂移），修正後第二輪變異實測「通過」）。內容：使用者裁決 C——
跟單用戶無法自行調整可用保證金，「可用保證金嚴重不足…請儘速入金」紅框／「偏低」黃框／卡片變色外框／Header「保證金偏低」pill 全部移除
（中英文案、CSS 一併刪），數字 <5% 黃、<2% 紅保留。**rsync 來源是 `git worktree` 的乾淨 commit 樹，不是工作樹**（工作樹當時有另一條線的
未追蹤 plan）；前提確認：正式機 `DEPLOYED_VERSION` 為 e4e9b9b＋§5.8i 單檔熱修，伺服器 `hyperliquid.py` sha 與本機 HEAD 逐位元一致，整包 rsync
不會蓋掉熱修。流程：§3.2 rsync 兩段 → `uv sync` 略過（pyproject 無變動，uv.lock mtime 仍 07-17）→ `find -prune var` chown root（非 root 檔 4＝.venv
symlink）→ §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → chown root → **只 restart `filet-dashboard`**（api／keysvc／
follower×3 未動；e4e9b9b→c1a8a37 之間 `src/` 只有已熱修的那一檔）→ `DEPLOYED_VERSION`。驗證：本機 vitest 757；正式機 `.next/static`＋`.next/server`
零殘留舊文案（`.next/cache/webpack/*.pack` 4 個命中是 webpack 舊快取，不被服務）；dashboard `Ready in 1536ms`；`systemctl --failed` 空；
`/ /dashboard /explore /strategies` 200；`filet_regression_check --http --ssh` 67/67 PASS。
⚠️ 回歸首跑 66/67：`/api/public/explore 契約` 報 JSON 截斷——**是檢查腳本的 bug 不是站台**：`http_status()` 只 `read(65536)`，探索回應已長到
66,238 bytes（curl 三次皆完整合法）。修法：上限提到 4 MiB（同 commit 的下一筆 docs commit 帶上），修後 67/67。
既有觀察（與本次無關，部署前已在發生）：API journal 每分鐘一行 `compose_rows：地址 0x4cae5b… enrich 失敗，改列 pending/enrich_error:
InvalidOperation(DivisionUndefined)`——已被降級處理、零 Traceback，待另案查該地址的 0/0 來源。

**2026-09-29 部署（commit `34b70e7`，13:15 UTC，熔斷後一律冷靜期自動恢復；引擎＋API＋前端，跟單中）：** plan
`docs/superpowers/plans/2026-09-29-total-drawdown-auto-rearm.md`。使用者裁決（客戶是懶人投資法，放著不會再進來操作）：絕對底線
`total_drawdown` 也走冷靜期自動恢復並於解鎖時清全期高水位（棘輪後果知情接受）；殘留暴險不擋自動恢復、只揭露；冷靜期地板 2 小時
（`config.RISK_COOLDOWN_MIN_HOURS`＋`effective_cooldown_hours()`，spec `min` 同源），「設 0＝只有簽章才恢復」語意作廢；客戶簽章
「立即恢復跟單」保留為快速通道。reviewer 兩輪（opus）：第一輪抓到 rebase 順序問題（先刪 ARM 再清高水位，中途被殺或清檔失敗＝每個
冷靜期平倉一次的死循環）→ 改為先清高水位、驗證清掉、再刪 ARM，兩條恢復路徑共用 `_rebase_lifetime_peak_or_stay`，變異實測改回舊順序
測試轉紅；心跳 `cooldown_hours` 改報地板值、API 三處同源；補 `owner_close` 永不自動恢復回歸釘。第二輪 PASS＋2 Warning（失敗告警
dedup_key、過時註解）已修。
前置確認：正式機 `DEPLOYED_VERSION`＝c1a8a37；四個 follower env 與唯一簽章記錄 cooldown 全為 12（**無 0 要遷移**）；ARM 檔只有
fbac652（owner_close 終態、無 unit）。流程：§3.2 rsync 兩段（工作樹乾淨，直接推）→ `uv sync` 略過（pyproject 無變動，uv.lock mtime 仍
07-17）→ `find -prune var` chown root（非 root 檔 4＝.venv symlink）→ 正式機 `filet-engine` Python 匯入新符號、`RISK_PARAM_SPECS`
cooldown min=2 → §4.2 `npm ci`＋`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → chown root → §9.2 restart `filet-api` →
`filet-dashboard` → `reload_follower.sh`（3 個 follower；keysvc 未動）→ `DEPLOYED_VERSION`。
⚠️ **`npm ci` 在 2 GB 機上跑了 14 分鐘**（RSS 880 MB、load 9、swap 300→107 MB 後回落），期間三個 follower 取樣仍每分鐘更新、零錯誤；
但回歸腳本的 ssh `find` 在高負載下逾時 120 秒炸掉一次，等 load 回 2.5 重跑即過。教訓：純 Python 改動不要順手重 build 前端；
package-lock 沒變時 `npm ci` 是白做（它會先刪 node_modules 再全裝），下次前端無改動就跳過 §4.2。
驗證：本機 pytest 3409／ruff 乾淨／vitest 757；`.next` 含新文案、舊文案零殘留；api／dashboard／follower×3 全 active，`systemctl --failed`
空；api `Uvicorn running`、dashboard `Ready in 2.8s`；本機 8700／3000 皆 200；restart 後三個 follower 取樣 2 秒內更新、心跳 38 秒內、
`halt=None`、`cooldown_hours=12`；f6b3e7 部位（BTC 0.0162／ETH 1.1299／HYPE 7.8）restart 後零成交（最後成交 07:08 UTC 為 leader
減倉鏡射）；`filet_regression_check --http --ssh` 67/67 PASS。journal 唯一 error 行仍是上述既有的 `compose_rows` enrich 警告。
已跟單客戶的冷靜期語意變更由使用者自行溝通。

**2026-09-29 部署（commit `c4632ac`，19:05 UTC，leader 顯示真相化＋leader 強平風險指標；API＋前端，follower 未重啟）：** plan
`docs/superpowers/plans/2026-09-30-leader-truth-and-liq-risk.md`（Task 1–11，三輪 reviewer：第一輪 2 Critical＋5 Warning、第二輪 2 Critical＋3 Warning
全修，第三輪「可部署」＋1 Warning 主線程修）。內容：(1) `/api/me/leader` 優先讀引擎心跳、退回名冊，回 `leader_source`；新狀態
`engine_no_leader`（撤銷後心跳 leader 為 None）；壞位址／非 dict 心跳退回名冊不 5xx；(2) 管理端 `scripts/set_follower_leader.py`
（§5.5.5）；(3) `hl_explore.risk_from_clearinghouse`（距強平 %＋維持保證金比，cross 同基準、殘量 <1% 權益不計）→ 探索列「距強平」欄、
交易員頁兩卡，門檻 15/30 只在 `web/src/lib/liqDistance.ts`；`EXPLORE_INDEX_VERSION` 4→5。流程照 §3.2 rsync 兩段 → `uv sync` 略過
（依賴無變動，uv.lock mtime 仍 07-17）→ `find -prune var` chown root（非 root 檔 4＝.venv symlink）→ §4.2 `npm ci`＋
`NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app` build → 舊 v4 快照備份 `explore_index.json.bak-v4-20260930` → restart `filet-api`、
`filet-dashboard` → `DEPLOYED_VERSION` → §5.5.5 更新 f438 名冊（dry-run 閘門：心跳 leader == 0xedea、白名單通過；備份
`followers.json.bak-20260930`）→ `filet_regression_check --http --ssh` 67/67 PASS。**§5.8c 預熱這次沒做也不需要**：§5.8e 之後 publisher
重啟後第一次有變更就從本機 `explore.db` 合成新版快照，實測 `initializing` 139 秒後恢復（300 列、含 risk），不打 HL；§5.8c 已補註。
驗證：`/api/public/traders/0xedea…` 的 `risk` 與交易所 `liquidationPx` 手算同向（差異來自 5 分鐘快取）；f438 引擎無 critical、
心跳 leader 仍 0xedea、部位未動。既有問題（非本次引入）：`compose_rows` 對 0x4cae5bed…7c34 每輪 enrich 失敗 `DivisionUndefined`
（重啟前 24h 已 1,377 次，列被降 pending）；`leader_changes.json` 的 f438 記錄名冊更新後未被 watcher 回收（回收只在 activate／heal
分支；引擎忽略已兌現 nonce，無害）。

**2026-09-30 熱修（commit `411c6b4`，12:42 UTC，權益指數歸零 guard；單檔 §5.8i，只重啟 filet-api）：** plan
`docs/superpowers/plans/2026-09-30-equity-index-collapse-guard.md`。探索 publisher 對 0x4cae5bed…7c34 每分鐘 enrich 失敗
`InvalidOperation([DivisionUndefined])`（重啟前 24h 1,377 次），根因 `leader_perf.compute_window_performance:475` 的 `ratio_returns`
在權益指數歸零（r == −1，合法）之後仍有區間時 0/0。使用者裁決方案 B：歸零後仍有任何後續區間 → 該窗 `insufficient`、reason
`equity_index_collapsed`，其他窗口照算；不切段（A）、不跳過除法（C）。reviewer 可部署＋2 Warning：W1 措辭已修（爆倉後尾端全 0
也判 collapsed，因修前同樣 0/0、TWR −1 本就不可達）；**W2 待使用者裁決**：`hl_explore.py:1119-1123` 對 `max_dd_pct is None` 的
回撤維度直接放行（既不 ineligible 也不 pending），本修法讓「所選窗歸零再入金」的地址可能帶著「回撤 —」上榜（修前該列卡在
enrich_error 不會上榜）——事故地址是 allTime 歸零、month 正常，不會立刻發生。同日另清掉 `leader_changes.json` 內 f438 已兌現的記錄
（`remove_satisfied_leader_change`，備份 `leader_changes.json.bak-20260930`）。流程：前提查核（DEPLOYED_VERSION == c4632ac、
`leader_perf.py` 逐位元一致）→ 上傳 commit 版 `leader_perf.py`／`trader_stats.py`（備份 `/tmp/*.py.bak-20260930`）→ 正式機 Python
重放 0x4cae（allTime insufficient／month ok）→ restart `filet-api` → 107 秒後新榜單發布、journal `enrich 失敗` 0 次 → `DEPLOYED_VERSION`
帶 hotfix note。

**2026-10-04 部署（commit `b9733c0`，11:27 UTC，儀表板隱藏 30D 報酬／跟單回撤＋探索表格 subgrid，純前端）：** plan
`docs/superpowers/plans/2026-10-04-dashboard-hide-twr-and-explore-subgrid.md`（builder 三個 task、reviewer 一輪 3 Warning 全修）。
內容：(1) 儀表板「-81.5% 30D」與「你的跟單回撤 -86.42%」兩個 TWR 數字對 follower 會被「入金與虧損同取樣區間」誇大
（0x438b…dce9 實例：單段 r=−69.55%，MDD 60%→86%；根因在 `leader_perf.compute_window_performance` 的 `Δpnl / prev_av`，
守門只抓 r<−1）——使用者裁決**不改算法、不改 API，只隱藏顯示**，值留在卡片根元素 `data-ret-30d-pct`／`data-max-drawdown-pct`
供 debug（同 bug 探索／交易員／策略頁共用，leader 中途入金同樣被誇大；日後要修＝分母加當段入金，且探索快照失效走 §5.8c）。
(2) 探索表格表頭與每列原各自獨立 grid，第 8 欄 `1fr` 依各列 min-content 解出不同寬，有持倉列第 9/10 欄右移、跟單鈕被切；
改 `.explore-table` 單一 grid＋列 `grid-template-columns: subgrid`，欄軌只定義一次（`@supports not` fallback 退回修改前行為），
曝險 cell 改直排；欄寬 46/164/88/minmax(7.5rem)/72/56/64/minmax(64px,1fr)/82/158。驗收腳本 `web/scripts/explore_align_check.mjs`
（production server、`LANG_UI=en` 量英文、逐 cell 溢出、stale CSS → exit 2）：繁中／英文 1280 寬皆 0px 誤差、無溢出。
前提：正式機 `DEPLOYED_VERSION`＝3994e35（熱修鏈），`src/**/*.py` md5 彙總與本機 HEAD **一致**（`2ce65652…`）、`package-lock.json`
md5 一致 → `uv sync` 與 **`npm ci` 皆略過**（node_modules 完整、Node v20.20.2）。流程：§3.2 rsync 兩段（本機工作樹乾淨，另加
`--exclude test-results`）→ `find -prune var` chown root（非 root 檔 4＝.venv symlink；`builder_accrued_snapshot.json` 仍 filet-engine 600）
→ §4.2 chown ubuntu → `NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app npm run build`（**9m19s**，2 GB 機、三 follower 在跑、
available 1.0 GB→1.1 GB、零 OOM）→ chown root → **只 restart `filet-dashboard`**（api／keysvc／follower×3 未動，NRestarts 皆 0）→
`DEPLOYED_VERSION`（note 記 frontend-only）。驗證：`/ /explore /dashboard /strategies` 200；對外 CSS chunk `c764f72ded7f16bc.css`
含 subgrid×2；`.next/server` 含 `data-ret-30d-pct`；`filet_regression_check --http --ssh` **67/67 PASS**；`systemctl --failed` 空。
⚠️ 第二次回歸曾 3 個 `/api/public/*` 契約逾時——**不是本次部署造成**：`journalctl _COMM=sudo` 顯示 11:33:38–47Z 另一個 Claude session
（spark-b6，已確認）把 `filet-api.service.d/explore-refresh.conf` 的 `EXPLORE_UPSTREAM_REFRESH` 改 0、`daemon-reload`、`restart filet-api`
（備份 `/tmp/explore-refresh.conf.bak-202610041133`）——那是對 **11:28–11:32 explore.db 2.26 GB IO 卡住、nginx 504** 事故的止血
（§5.8k Step 0、plan `2026-10-04-explore-db-purge-vacuum-alerting.md`），與本次部署無關；回歸恰好撞上重啟的 10 秒，API 回來後第三次 67/67。
本次部署唯一的對外影響：`restart filet-dashboard` 的 **11:26:23–29Z 六秒**內 nginx 對 `/`、`/dashboard` 等頁面回 502（next-server 冷啟空窗，
歷次純前端部署皆同；API 不受影響）。教訓：同機多個 session 同時操作正式機時，部署記錄要先看 sudo journal 分清誰動了什麼。
回歸第 2、3 層（testnet E2E／瀏覽器）未跑：無後端與簽章流程改動，刻意略過。回滾＝`git checkout ace214c -- web/` 後重跑 §4.2＋restart dashboard。

**2026-10-04 部署（commit `690f678`，13:09–13:12 UTC，儀表板淨 PnL 不再重複扣 builder fee；§5.8i 兩檔熱修 over b9733c0）：** plan
`docs/superpowers/plans/2026-10-04-dashboard-net-pnl-no-double-fee.md`（builder＋impl-worker 各一 task、reviewer PASS 零 finding、全套 3508 綠）。
根因：`app.py::_dashboard_pnl_and_return` 的 `net = cum_pnl − fees_paid`，但 HL `pnlHistory` 已含全部手續費（含 builder fee）——
follower 0x438b…ce9 用 `userNonFundingLedgerUpdates` 入金合計 62,883.32 對 `accountValue` 56,279.12 得 −6,604.20，與 `pnlHistory` 的
−6,604.18 獨立吻合，儀表板卻顯示 −7,473.16（多扣 869）。改：`net = cum_pnl`、`fee_share` 分母改 `|cum_pnl + fees_paid|`（扣 builder fee 前損益）；
文案「已扣 builder fee」→「已含手續費」／「fees included」。**為什麼不走 §3.2 整包**：main 上 7383773..d1b68b4（explore purge 鏈）尚未部署、
屬 spark-b6 維護窗範圍，整包會把它帶上去；兩個熱修檔在正式機與 b9733c0 逐位一致且 purge 鏈沒碰它們（`git diff --stat b9733c0..d1b68b4 -- 兩檔` 空）。
流程：上傳 commit 版兩檔（備份 `/tmp/app.py.bak-202610041309`／`/tmp/copy.ts.bak-202610041309`）→ `install root 644` → `sudo -u filet-api` import OK →
restart `filet-api`（13:09:46Z，`EXPLORE_UPSTREAM_REFRESH=0` 未變）→ §4.2 chown ubuntu → `NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app npm run build`
（**63 s**，`.next/cache` 260 MB 命中；上次 9m19s 是冷 build）→ chown root → restart `filet-dashboard`（13:12:29Z，1 s 回 200）→ `DEPLOYED_VERSION`
（hotfix note；第一次誤用 `HEAD`＝spark-b6 剛 commit 的 3f37722，13:16Z 改正為 690f678）。驗證：正式機本機 `/ /explore /dashboard /strategies /advanced`
200、`.next` 對外 chunk `6005-03e251e02dd78635.js` 含新文案、舊文案只剩 `.next/cache`。
⚠️⚠️ **事故（我方造成，13:12:29–13:16:52Z）**：`filet-dashboard.service` 的 `Wants=filet-api.service`——spark-b6 已於 13:11:34Z 開 nginx 維護旗標
（`/var/www/maintenance/ON`，全站 503）、13:12Z `stop filet-api` 並啟動離線 purge+VACUUM（`/tmp/spark-sync/deploy/ops/explore_offline_maintenance.py`，
log `/tmp/explore-maint-202610041312.log`）；我 13:12:29Z `restart filet-dashboard` 把 **api 連帶拉起**，VACUUM 期間 api 在線 4.5 分鐘
（journal 無 sqlite/locked 錯誤），13:16:52Z 由我 `stop filet-api` 恢復對方狀態。對外 503 是維護頁（`Retry-After: 900`），不是本次部署造成。
**判準**：(1) 動正式機前先看 `/var/www/maintenance/ON` 與 `/tmp/spark-sync` 是否存在＝別人在維護窗內；(2) restart 任何 unit 前
`systemctl show <unit> -p Wants -p Requires`，dashboard 會把 api 帶起來；(3) 兩個 session 同時操作同一台機時，`DEPLOYED_VERSION` 用**明確 commit**
寫，不用 `git rev-parse HEAD`（HEAD 可能已被另一 session 推進）。
⚠️ **待 spark-b6 處理**：`/tmp/spark-sync` 於 11:55Z stage，`app.py`（52f3bd68）／`copy.ts`（690e4cef）是**修法前版本**——第二段 rsync 前必須
從 ≥ `690f678` 重新 stage，否則本次修法被靜默蓋回。`filet_regression_check --http --ssh` 在維護旗標下必 FAIL（503／405），維護窗結束後重跑。
回滾＝裝回 `/tmp/*.bak-202610041309` 兩檔→restart api→重 build→restart dashboard（或 §9.3 回 b9733c0）。

**2026-10-25 部署（commit `f035faf`，05:13–05:24 UTC，EIP-6963 多錢包選單；純前端 over 964b471）：** plan
`docs/superpowers/plans/2026-10-24-wallet-picker-eip6963.md`（Task 1–9；reviewer 兩輪，第二輪 PASS 0/0/0；vitest 815 綠）。
內容：wagmi `multiInjectedProviderDiscovery: true`、五處連線登入收斂成 `lib/useWalletLogin`＋`lib/walletChoice`＋`components/WalletPicker`、
noWallet 文案改點名 MetaMask／Rabby。964b471..f035faf 只動 `web/`、docs、RUNBOOK、一個 Python 測試檔——無 `src/`、無 pyproject、
`package-lock` md5 與正式機相同 → 不 `uv sync`、不 `npm ci`、**不重啟 filet-api**。
前置三查全乾淨（無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 空；unit 自 10-04 未動；三個 spark peer session 皆 idle；
05:00Z 的 sudo 是 explore-obs cron）。來源＝`git push` 後從 origin/main `f035faf` 開的乾淨 worktree（工作樹另有兩個別人的未追蹤 research 檔，刻意不帶）。
流程：§3.2 兩段 rsync（`diff -rq` 31 行差異全在預期檔案）→ chown root（prune var）→ §4.2 build **1m41s** → chown root → restart `filet-dashboard`
（05:18:05Z，**2 秒**回 200；api 全程 active）→ `DEPLOYED_VERSION`。
⚠️ **第一次回歸 66/67**：唯一紅的是「sitemap.xml host 與 HOST 一致」——我照 §4.2 當時的範例 `NEXT_PUBLIC_SITE_ORIGIN=https://app.filet.trade`
烤 bundle，但那是程式碼佔位預設值、**沒有 DNS**；正式網域是 `trade.filet.app`（nginx server_name／certbot）。部署前正式機的 964b471 bundle
sitemap 也是佔位值，屬既有錯誤。05:20Z 以 `https://trade.filet.app` 重 build（14 s 命中 cache）→ restart dashboard（05:21:59Z，2 秒）→
sitemap 10 條全為 trade.filet.app → **回歸 67/67 PASS**；§4.2 範例已改成正式網域並加警告。
對外驗證（本機 curl）：`/ /strategies /explore /advanced /sitemap.xml` 200；CSS `68fe2d7e0a5394a2.css` 含 `wallet-picker-overlay{z-index:100}`、
chunk `6005-b5960de8c4ff65f7.js` 含新文案。正式機內 curl 自己的公開網域回 000（hairpin NAT），對外驗證只能從外面打。
本次對外影響：兩次 restart dashboard 各約 2 秒 502 空窗。回歸第 2、3 層未跑（無後端與簽章流程改動）。
使用者於 2026-10-25 在裝了 MetaMask＋Rabby 的 Chrome 開 https://trade.filet.app/ 實機確認選單與登入正常，本次部署結案。
回滾＝§9.3 回 964b471 的 `web/`（`git checkout 964b471 -- web/` 後重跑 §4.2＋restart dashboard）；後端無變動不需回滾。

**2026-11-15 白名單變更（03:05:00 UTC，Filet Alpha 改指 `0xf97a…ddd1`；只改正式機 `leaders.json` 一個檔，無程式碼部署、無重啟）：** plan
`docs/superpowers/plans/2026-11-15-filet-alpha-leader-swap.md`。使用者裁決：只換展示與新客戶入口，既有 follower 不動。
內容：精選白名單由兩筆改三筆——`Filet Alpha`（slug `alpha`、featured）位址由 `0xfb9c…9760` 改為
`0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1`，description 改「Filet 精選訊號（mainnet）。正常營運中，開放新客戶。」；舊位址保留為
`Filet Alpha (Legacy)`（slug `alpha-legacy`、`enabled: true`、`accepting_new: false`、非 featured）；Ultron 逐位元不變。
前置三查乾淨（無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 空；近 3 小時 sudo 只有 explore-obs cron 與本 session）。
安裝前以正式機程式驗證候選檔 9/9 PASS：`merge_leaders` 後 `is_still_permitted(舊)` True（三個 follower 不被收尾）、`is_selectable(舊)` False、
`is_selectable(新)` True、Ultron 兩述詞不變、其餘 registry 位址 permitted 狀態零變化。安裝＝同目錄 `leaders.json.tmp`（root:root 644）→ `mv`
（rename，不會被讀到半份）。sha256 舊 `4a5becda…`、新 `b5a8f012…`。
驗證：`/api/public/strategies` 回 `alpha`→新位址（featured、running、follower_count 0）、`alpha-legacy`→舊位址（paused、follower_count 3）、
`ultron` 不變；三個詳情端點 200；瀏覽器實看首頁主推卡 leader 連結為新位址、`/strategies` 三張卡（Legacy 顯示「暫不開放新跟單」）。
安裝後 7 分鐘三個 follower（`f438b3…`／`f6b3e7…`／`fd149b…`）仍 `active (running)`、`NRestarts` 與啟動時間戳不變、心跳持續更新且 leader 仍為舊位址、
`killswitch_tripped` False、journal 零訊息；`filet_regression_check --http --ssh` **67/67 PASS**。
⚠️ 已知且使用者接受的兩點：(1) 新位址策略卡數字（總報酬約 +3800%、年化波動約 638%、單日最佳 +290%）疑含早期小權益／入金放大，公式未修；
(2) 新位址是 HL `unifiedAccount`，引擎以 perp accountValue 當 leader 權益，新 follower 的鏡射槓桿約為 leader 實際槓桿的 1.8 倍，
`max_target_leverage` 預設不設上限——引擎未修。
未改：repo 內三處預設 leader（`copytrade/config.py`、`filet/leaderboard.py`、`scripts/copytrade_daily_report.py`，日報仍需以舊位址對帳）、推薦碼 `FILET`。
回退＝`sudo cp -p /opt/filet/spark/var/filet/leaders.json.bak-20261115-alpha-swap /opt/filet/spark/var/filet/leaders.json.tmp &&
sudo mv /opt/filet/spark/var/filet/leaders.json.tmp /opt/filet/spark/var/filet/leaders.json`（不需重啟）。

**2026-11-15 部署（commit `bbfe266`，03:24–03:28 UTC，純前端 over f035faf；首頁證據列文案）：** 使用者指示：Filet Alpha 已改指非自營位址，
首頁「自營策略連續實盤」改「精選策略連續實盤」（EN `in-house strategy` → `featured strategy`），只動 `web/src/lib/copy.ts` 兩行；vitest 815 綠。
f035faf..bbfe266 只有 docs、RUNBOOK 與這一檔——`package-lock`／`pyproject` md5 與正式機相同 → 不 `npm ci`、不 `uv sync`、不重啟 filet-api。
前置查：無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 空、peer session spark-a2 idle、近 15 分鐘 sudo 只有 cron 與本 session。
來源＝本機 `bbfe266` 的乾淨 worktree（**尚未 push**）。§3.2 兩段 rsync（`diff -rq` 只有 RUNBOOK、兩份 plan、`copy.ts`）→ chown root（prune var）→ §4.2 build。
⚠️⚠️ **事故（我方造成，約 03:25–03:28Z，約 3 分鐘）**：第一次 `npm run build` 在 `next/font` 抓 Google Fonts（JetBrains Mono）時失敗
（`TypeError: Cannot read properties of null (reading '1')`，`loader.js:122`；隨後 curl 同一 URL 回 200，判定為暫時性）。`next build` 一開始就清掉舊
`.next`（`BUILD_ID` 消失），仍在跑的 `next start` 頁面 HTML 回 200，但舊 hash 的 JS／CSS 全回 **400**——對外頁面無樣式、無互動。立即重跑 build
（65 s 成功）→ restart `filet-dashboard`（03:27:59Z，2 秒回 200）→ 首頁 18 個靜態資源全 200。
**判準**：(1) 現行流程在「build 開始 → restart」之間，舊 chunk 本來就不存在（正常約 1–2 分鐘、資源 400），build 失敗會把這段拉長到修好為止——
build 失敗時**先重跑 build，不要先查原因**；(2) 結構性修法（未做，待裁決）＝在另一個目錄 build 成功後再原子換入 `.next`，或字型改自架（`next/font/local`）
拿掉 build 期對 Google 的網路依賴。
驗證：`/ /strategies /strategies/alpha /strategies/alpha-legacy /explore /advanced /sitemap.xml` 200；對外 chunk 含新文案 1 個、舊文案 0 個；
sitemap 10 條皆 `trade.filet.app`；瀏覽器實看首頁證據列為「精選策略連續實盤」；三個 follower 未動（心跳持續、leader 仍舊位址）；
`leaders.json` sha 仍 `b5a8f012…`（`var` 未被 rsync 碰到）；`DEPLOYED_VERSION`=`bbfe266`；`filet_regression_check --http --ssh` **67/67 PASS**。
回滾＝§9.3 回 f035faf 的 `web/`（重跑 §4.2＋restart dashboard）；後端無變動。

**2026-11-17 部署（commit `dd0346c`，13:54–13:57 UTC，over bbfe266；策略績效公式＋曲線時間戳＋首頁只列開放中策略＋進階模式文案＋前端部署腳本首次使用）：**
plan `docs/superpowers/plans/2026-11-16-strategy-return-hl-roi.md`、`docs/superpowers/plans/2026-11-17-perf-followups-and-build-swap.md`。
使用者 2026-11-17 同意三步：正式機演練 → push → 部署。bbfe266..dd0346c 共 36 檔（後端 `leader_perf.py`／`strategies.py`／`publicapi/app.py`／`hl_explore.py`，
其餘為前端、測試、文件與 `deploy/ops/web_build_swap.sh`）；`package-lock`／`package.json`／`pyproject` md5 與正式機相同 → 不 `npm ci`、不 `uv sync`。
**演練（11:28–13:52Z，只寫 `/tmp`，事後已清）**：結果與發現的兩件事見 §4.2「演練與首次部署結果」。真 build 那一項因演練用的假重啟指令握住輸出管道，
腳本在重啟步驟卡了 2 小時 19 分（不是線上會用的 `systemctl restart`）；排除後該項通過。
**push**：`dc3e070..dd0346c`（8 個 commit）。
前置查（13:53Z）：無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 0、`filet-dashboard` 有 `Wants=filet-api`（重啟 api 不會連帶重啟它）、
peer session spark-bd／spark-a2／spark-7d 皆 idle。來源＝`dd0346c` 的乾淨 worktree（已 push）。
步驟與時間：§3.2 兩段 rsync（第二段先 `--dry-run --itemize-changes`：內容有變的恰為 git diff 的 36 檔，另刪 `DEPLOYED_VERSION` 與 `web/next-env.d.ts`）
→ chown root／`chmod go-w`（prune var；樹內非 root 檔案 0、`uv.lock` mtime 未變、`var/` 擁有者未變）13:54:31Z
→ 備份 `/var/lib/filet-api/explore_index.json` 為 `explore_index.json.bak-v5-20261117` → `sudo systemctl restart filet-api` 13:54:39Z
（`EXPLORE_INDEX_VERSION` 6；重啟後 6 秒由 publisher 從本機 `explore.db` 發布 v6 快照，沒有出現空榜）
→ 前端 `NEXT_PUBLIC_SITE_ORIGIN=https://trade.filet.app bash deploy/ops/web_build_swap.sh` 13:55:10–13:56:24Z：結束碼 0、build 69 s、
`BUILD_ID` `2aRMQ8sWMs8RJcCPUlrqP` → `e6zp--U4yCW_ZOLICXR4p`、`filet-dashboard` 重啟 13:56:22–24Z（1 秒 Ready）、健康檢查首頁 200＋18 個靜態資源 200；
**整個過程線上沒有靜態資源 400 的空窗**（對照 2026-11-15 舊流程的 3 分鐘事故）。舊版留在 `web/.next-prev`（`2aRMQ8…`＝bbfe266）。
→ `sudo systemctl start filet-leaderboard.service` 13:56:43–46Z（watchlist 3/3 ok；不跑的話 `/api/leaders` 會沿用當天 00:13Z 舊公式的快照到隔天）
→ `DEPLOYED_VERSION`=`dd0346c7652b59bd90c477722749b8a80527d1fa`（13:56:36Z）。
驗證：`/api/public/strategies` Filet Alpha 總報酬 +1055.95%（HL 排行榜 ROI 定義；修正前顯示約 +3800%）、最大回撤 −31.96%、Sharpe 1.34、N=84；
Filet Alpha (Legacy) −22.17%；Ultron −15.77%（修正前 +399%，實際累計損益約 −$82 萬）。watchlist 快照 11-16 對 11-17：Ultron perp 全期 `twr` 3.99 → −0.149、
`best_day_return` 4.91 → 0.17、`annualized_vol` 12.7 → 0.43，並新增 `roi`／`periods_per_year`／`return_sample_count` 欄位。
`/api/public/explore` 200、`initializing` false、快照檔 `version` 6。瀏覽器實看：首頁主推卡 Filet Alpha +1057.34%、策略清單只有 `alpha` 與 `ultron`（Legacy 不在首頁）、
證據列「精選策略連續實盤」；`/strategies` 三張卡（Legacy 顯示「暫不開放新跟單」）；`/strategies/alpha` 曲線 X 軸為 2024-06～2026-11 的時間刻度、
方法論為「Hyperliquid 排行榜 ROI 定義」「區間勝率」「最佳 / 最差單期」、N=84、85 個取樣點；`/advanced` 兩處 DYOR 聲明；`/explore` 50 列；各頁 console 無錯誤。
三個 follower（`f438b3…`／`f6b3e7…`／`fd149b…`）未動：`ActiveEnterTimestamp` 仍為 2026-11-05、`NRestarts` 1／2／1 不變、心跳持續更新且 leader 仍為 `0xfb9c…9760`；
`filet-api` 重啟後 journal 無 Traceback／ERROR；`filet-dashboard` 重啟後唯一的錯誤行是 `Failed to find Server Action "x"`（外部掃描請求，部署前兩天已出現 34 次）；
`filet_regression_check --http --ssh` **67/67 PASS**。
回滾：前端＝`bash /opt/filet/spark/deploy/ops/web_build_swap.sh --rollback`（只在 `web/.next-prev` 還在時有效；下一次 §3.2 部署或下一次腳本執行會清掉它）；
後端＝§9.3 回 bbfe266，並把 `explore_index.json.bak-v5-20261117` 放回 `explore_index.json` 後重啟 `filet-api`（v5 程式不讀 v6 快照）。
未做：§4.2 列的重啟步驟逾時修法；repo 內三處預設 leader 仍是舊位址（2026-11-15 記錄的已知事項，不變）。

**2026-11-17 部署（commit `e9a67c7`，14:28–14:29 UTC，純前端 over dd0346c；`/strategies` 只列開放新跟單的策略）：** 使用者指示：`/strategies` 與首頁同步，
策略清單只剩 Filet Alpha 與 Ultron。只動 `web/src/app/strategies/page.tsx`（取回資料後 `filter((x) => x.listable)`）與其測試（新增兩個，拿掉過濾時兩個都失敗）；vitest 863 綠。
dd0346c..e9a67c7 另含 `6c2d75e` 的文件（RUNBOOK、兩份 plan）；`package-lock`／`pyproject` md5 與正式機相同 → 不 `npm ci`、不 `uv sync`、不重啟 `filet-api`。
前置查（14:27Z）：無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 0、peer session spark-bd／spark-a2／spark-7d 皆 idle。來源＝`e9a67c7` 的乾淨 worktree（已 push）。
§3.2 兩段 rsync（第二段先 dry-run：內容有變的恰為 5 檔，另刪 `DEPLOYED_VERSION` 與上一次留下的 `web/.next-prev`）→ chown root（prune var；樹內非 root 檔案 0）14:28:02Z
→ `web_build_swap.sh` 14:28:03–14:29:11Z：結束碼 0、build 63 s、`BUILD_ID` `e6zp--U4yCW_ZOLICXR4p` → `7D3KYXJFdH4mfISzjckSa`、健康檢查首頁 200＋18 個靜態資源 200；
舊版（dd0346c 的 bundle）留在 `web/.next-prev`。`DEPLOYED_VERSION`=`e9a67c7941456b7374b9d60b3148d0f2559da484`。
驗證：瀏覽器實看 `/strategies` 只有 `alpha`、`ultron` 兩張卡＋進階模式卡，頁面不再出現「Legacy」與「暫不開放新跟單」，console 無錯誤；
`/strategies/alpha-legacy` 仍 200、標題 Filet Alpha (Legacy)、顯示「暫不開放新跟單」（既有跟單者仍可直接開啟，只是清單不再連過去）；首頁不變。
三個 follower 未動（`ActiveEnterTimestamp` 仍 2026-11-05、`NRestarts` 不變、心跳 15 秒內）；`filet-api` 未重啟（自 13:54:40Z）；
`filet_regression_check --http --ssh` **67/67 PASS**。
回滾＝`bash /opt/filet/spark/deploy/ops/web_build_swap.sh --rollback`（`.next-prev` 還在時），或 §9.3 回 dd0346c 的 `web/` 後重跑腳本；後端無變動。

**2026-11-17 補記（無部署）：前端型別檢查成為固定指令。** `web/` 兩個測試檔累積了 30 個型別錯誤（最早 2026-08-31），一直沒被發現——
`next build` 照常通過、repo 內也沒有任何步驟跑 `tsc`。已修（commit `9e3bdbf`，只動測試檔，行為不變），並新增 `npm run typecheck`（`tsc --noEmit`），
列入 §8「驗收 4」四層回歸的第 1 層（離線）與專案 `CLAUDE.md` 的指令清單。`web/package.json` 因此只多一行 script——`package-lock.json` 不變，下次部署**不需要** `npm ci`。

**2026-11-21 部署（commit `eb4a677`，17:52–17:54 UTC，四檔熱修 over e9a67c7；觸發單「告警先行」＝T2）：** plan
`docs/superpowers/plans/2026-11-21-trigger-order-mirroring.md`。起因：2026-11-21 leader `0xfb9c…9760` 掛倉位止盈止損（數量 0，被 `_build_desired`
靜默丟掉、零告警）與固定數量止損限價（被下單層拒絕 → 每輪 settle 重試 → 每 15 分鐘一則無法處理的 CRIT），follower 都沒有鏡射。
本次只上「開關關閉時的行為」：新增 `COPY_MIRROR_TRIGGERS`（預設關、三個 follower 的 env **都沒有設**），leader 的觸發單一律在 `_build_desired` 略過，
改發一則 `[未鏡射] leader 在 <幣> 有 N 張止盈／止損觸發單…` 的 warn：每幣一則、送出成功才記為已告警、每幣每 300 秒至多嘗試一次、
以該幣觸發單 oid 集合去重（集合沒變就不重發）。**鏡射本身（T3／T4）不在這次部署內**；限價單路徑未改。
使用者 2026-11-21 同意 T2 先行部署並授權合併 push。三輪 opus fresh 審查（第一輪 2 Warning、第二輪 2 Warning、第三輪 0 Critical／0 Warning；
每輪都自做變異），主線程另親跑變異 5 條；該樹全套 `3716 passed`。
46c8d99..eb4a677 的 `src/` 只動四檔：`copytrade/{config,orders}.py`、`exchange/{base,hyperliquid}.py`（另含 plan、T1 探針腳本與測試，對 runtime 無差）。
前置查（17:32Z、17:52Z 各一次）：`DEPLOYED_VERSION`=`e9a67c7`；e9a67c7..46c8d99 的 `src/` 無差異；四檔在正式機與 `46c8d99` 逐位元一致（§5.8i 前提 2）；
無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 0；過去三小時的 sudo 記錄只有排程取樣與本 session 的唯讀查詢（peer session spark-25 idle、未動正式機）；
三個 follower 的進程 environ 都沒有 `COPY_TG_MUTED`（warn 不會被靜音）。
程序（§5.8i 的多檔版）：先 `git push origin t2-deploy:main`（46c8d99..eb4a677 快轉）→ 四檔以 `git show eb4a677:<路徑>` 匯出、tar 上傳到 `/tmp/t2up`（md5 與本機一致；
macOS 的 `._*` 伴生檔只留在暫存區，逐檔 `install`、不整目錄複製）→ 備份原檔到 `/tmp/t2bak-20261121/`（root 600，含 `DEPLOYED_VERSION.bak`）→
`install -o root -g root -m 644` 四檔並 `diff -q` → `filet-engine` 與 `filet-api` 兩個 user 各做 import 驗算（`ReconcileState().trigger_warn_attempt_at == {}`、
`CopySettings().mirror_triggers is False`、`OpenOrder` 有 `is_position_tpsl`）→ `reload_follower.sh` 17:53:16–17:53:22Z 滾動重啟三個 follower。
`filet-api`／`filet-dashboard` **未重啟**（`OpenOrder` 只多一個帶預設值的欄位，下次重啟自然載入）。
→ `DEPLOYED_VERSION`=`eb4a67738ecb037f238fff3e0a60861c6dea7156`，note 記錄「四檔熱修 over e9a67c7」。
驗證：三個 follower `active`、`NRestarts` 0；重啟後 journal 無 Traceback／error／critical；心跳檔 17:53:21–27Z 與 17:54:02Z 兩次重寫（週期有在推進）；
`filet_regression_check --http --ssh` **67/67 PASS**。部署當下 leader 與兩個有資金的 follower 都已無倉位、無掛單，
**所以新的 warn 尚無端到端證據**——下一次 leader 掛觸發單時，TG 應出現一則 `[未鏡射]` warn、且不再有「掛單重試後仍不符…trigger 單 M1 尚不支援」的 CRIT。
告警只送 Telegram、不落檔，正式機 journal 看不到它。
⚠️ 踩到的小坑：`sudo chmod 600 /tmp/t2bak-…/*` 的萬用字元由非 root 的 shell 展開，目錄是 root 700 → 展不開 → 指令失敗，`set -e` 讓後面的 import 驗算沒跑
（四檔已裝好、follower 尚未重啟，無影響）；改成 `sudo sh -c "chmod 600 …/*"` 後續跑。
回滾＝把 `/tmp/t2bak-20261121/` 的四個檔 `install` 回 `src/spark/{copytrade,exchange}/` 再跑 `reload_follower.sh`（`/tmp` 重開機會清；清掉後改用 `git show 46c8d99:<路徑>`）。
未做：開關尚未對任何 follower 開啟；T3（交易所寫入層）／T4（引擎鏡射）／T5（testnet 端到端）在分支 `feat/trigger-order-mirroring`，審核通過後另行部署。

**2026-11-22 部署（commit `b7501ee`，00:51–00:53 UTC，八檔熱修 over eb4a677；觸發單鏡射的程式上線、**開關仍關**＝T3＋T4）：** plan
`docs/superpowers/plans/2026-11-21-trigger-order-mirroring.md`、testnet 實測 `docs/superpowers/research/2026-11-21-trigger-order-probe.md`。
內容：交易所寫入層支援觸發單（`place_order` 觸發／倉位型、字串 status `"waitingForTrigger"` 解析、`ResilientExchange.bulk_orders`、`OpenOrder.is_pending_child`）
與引擎鏡射（倉位止盈止損以 `grouping="positionTpsl"`、數量 0 鏡射；固定數量止損／止盈；條件進場單；觸發單一律撤單重掛不 modify；
reduce-only 觸發單豁免最小名目；母單未成交的附帶子單略過）。`COPY_MIRROR_TRIGGERS` 預設關、三個 follower 的 env **都沒有設**，
所以這次部署後的實盤行為與 `eb4a677` 相同（略過＋`[未鏡射]` warn），鏡射路徑不會被走到。
驗證鏈：離線全套 `3795 passed`；testnet 端到端 E1–E9 九個情境全部 PASS（倉位型／固定數量／條件進場的掛、改、撤、連續不重掛，以及止損與條件進場單**在交易所端真的觸發**，
以 `historicalOrders` 的 `triggered` 與成交 oid 為證；research 檔 §6）；T6 opus 審核：開關關閉時與 `eb4a677` 行為相同、可部署，19 條變異抓到 18 條（存活的一條已補測試 `7f72902`）。
**⚠️ 未開開關的原因（待使用者裁決）**：T6 審核 Warning——部位安全網用的是本輪開頭讀的 leader 倉位（`loop.py` 第 3 段只讀一次），follower 倉位則在安全網執行時重讀（`loop.py` `_safety_net`）。
鏡射止損後 leader 與 follower 的止損會同時在交易所觸發；若觸發時點落在這兩次讀取之間（每輪約 3–5 秒，含 `settle_seconds`），安全網會看到「leader 有倉、follower 無倉」而以市價把剛被止損平掉的倉位開回來，下一輪再平。
每次止損約 5–8% 機率；同一機制在已鏡射的 reduce-only 限價止盈早已存在。選項（接受／只在「新開倉」分支前重讀 leader 該幣倉位／先只開一個帳戶觀察）已呈使用者，**裁決前不得對任何 follower 設 `COPY_MIRROR_TRIGGERS=true`，也不得把預設改為開**（plan D15 的第 3、4 步暫停）。
eb4a677..b7501ee 的 `src/` 只動八檔：`copytrade/{executor,loop,orders,shadow}.py`、`exchange/{base,fakes,hyperliquid}.py`、`resilience.py`（`loop.py` 只改一句 warn 文案、`shadow.py` 只改註解）；
另含 `scripts/testnet_trigger_e2e.py`、測試與文件，對 runtime 無差，未上傳。
前置查（2026-11-21 18:15Z、2026-11-22 00:51Z 各一次）：`DEPLOYED_VERSION`=`eb4a677`；八檔在正式機與 `eb4a677` 逐位元一致；無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 0；
T2 上線後 7 小時三個 follower `NRestarts` 0、journal 零 traceback／error／critical。
程序（§5.8i 多檔版，同 2026-11-21 那次）：`git push origin feat/trigger-order-mirroring:main`（eb4a677..b7501ee 快轉）→ 八檔以 `git show b7501ee:<路徑>` 匯出、
`COPYFILE_DISABLE=1 tar` 上傳到 `/tmp/t34up`（md5 與本機一致；加這個環境變數後不再帶 macOS 的 `._*` 伴生檔）→ 備份到 `/tmp/t34bak-20261122/`（root 600，含 `DEPLOYED_VERSION.bak`）→
逐檔 `install -o root -g root -m 644`＋`diff -q` → `filet-engine`／`filet-api` 兩個 user 各做 import 驗算（`CopySettings().mirror_triggers is False`、`Order` 有 `trigger_px`、
`OpenOrder` 有 `is_pending_child`、`ResilientExchange.bulk_orders`、`HyperliquidAdapter._place_trigger_order` 存在）→ `reload_follower.sh` 00:51:51–57Z 滾動重啟三個 follower。
`filet-api`／`filet-dashboard` 未重啟。→ `DEPLOYED_VERSION`=`b7501ee522d4b2dabd5b3606322e7f2d280b388a`，note 記錄熱修鏈與開關狀態。
驗證：三個 follower `active`、`NRestarts` 0；三個進程 environ 都沒有 `COPY_MIRROR_TRIGGERS`（＝預設關）；重啟後 journal 零 traceback／error／critical；
心跳檔 00:52:02Z、00:53:02Z 連續兩輪重寫；`filet_regression_check --http --ssh` **67/67 PASS**。部署當下 leader 與 follower 皆無倉位、無掛單。
回滾＝把 `/tmp/t34bak-20261122/` 的八個檔 `install` 回原路徑再跑 `reload_follower.sh`（回到 `eb4a677`；`/tmp` 重開機會清，清掉後用 `git show eb4a677:<路徑>`）。
開關的開法（裁決後）：在該帳戶的 follower env 加 `COPY_MIRROR_TRIGGERS=true`（先備份 env 檔）→ 重啟該 follower → 以進程 environ 驗證；關法＝設 `false` 或刪該行後重啟。
> ⚠️ **上一行的關法自 2026-11-22 11:28Z（`de4a816`，下一條）起失效**：預設已改為開，「刪該行」＝回到預設＝**開**。現行關法只有一種：該帳戶 env 設 `COPY_MIRROR_TRIGGERS=false`＋重啟。

**2026-11-22 部署（commit `de4a816`，11:28 UTC，三檔熱修 over b7501ee；觸發單鏡射開關**預設改為開**＝T7／plan D15；同日 11:01 UTC 先對 `f438b3…` 單獨開啟）：** plan
`docs/superpowers/plans/2026-11-21-trigger-order-mirroring.md`（§6 T7、§4 D15、§7 R11）。
使用者 2026-11-22 裁決：R11（止損觸發後可能被部位安全網以市價重開一輪，每次止損約 5–8%）**不修、安全網不動**，直接照 D15 開啟；風險已知並接受。
第一步（11:01Z，只動 env）：`/etc/filet/followers/f438b3….env` 備份為同目錄 `….env.bak-mirrortrig-202611221101` → 檔尾加 `COPY_MIRROR_TRIGGERS=true` → 只重啟該 follower →
進程 environ 確認 `COPY_MIRROR_TRIGGERS=true`、`NRestarts` 0、心跳 11:02:02Z→11:03:02Z 連續重寫（`no_action`）、journal 零輸出。
第二步（11:28Z，程式）：`CopySettings.mirror_triggers` 預設 `False`→`True`（`6e07b2f`；`_build_desired` 的函式參數預設刻意維持 `False`，正式路徑唯一呼叫點傳 `settings.mirror_triggers`）；
`executor.py`／`orders.py` 只改 docstring；兩個 `deploy/follower.env*.example` 加說明註解（`de4a816`，不含生效設定行）。離線全套 3796 passed、ruff 0 錯；
變異（預設改回 False）兩條測試轉紅（主線程親自重現）；`reviewer` 審核 0 Critical、程式面 0 Warning，兩項文件 Warning（共用範本的關閉說明、上一條的「刪該行」關法）已修。
程序 §5.8i 多檔版：前提——`DEPLOYED_VERSION` 為 `b7501ee`、正式機五個檔 md5 與 `b7501ee` 逐位元一致、無維護旗標、無 `/tmp/spark-sync`。`git archive de4a816` 打包五個檔上傳 → md5 核對 →
備份到 `/tmp/t7bak-20261122/`（root 700／600）→ 逐檔 `install -o root -g root -m 644` → `filet-engine` user import 驗算（`CopySettings().mirror_triggers`＝True、`from_env({})`＝True、
`COPY_MIRROR_TRIGGERS=false`＝False）、`filet-api` user `import spark.publicapi.app` → `reload_follower.sh` 11:28:38–44Z 滾動重啟三個 follower。`filet-api`／`filet-dashboard` 未重啟
（`publicapi` 不建構 `CopySettings`）。→ `DEPLOYED_VERSION`=`de4a816989b12b8fea7d8f1fb0bb3c9f2b128f72`。
驗證：三個 follower `active`、`NRestarts` 0；進程 environ：`f438b3…` 為 `COPY_MIRROR_TRIGGERS=true`（env 那一行留著，與預設同向）、`f6b3e7…`／`fd149b…` 未設（＝預設開）；
`/etc/filet/follower.env.template` 無此鍵（新啟用帳戶＝預設開）；心跳 11:29:02Z、11:30:02Z 三個帳戶連續兩輪重寫（`no_action`）；重啟後 journal 零輸出；
`filet_regression_check --http --ssh` **67/67 PASS**。部署當下 leader（`0xfb9c…9760`）與 follower 皆無倉位、無掛單——**觸發單鏡射在主網尚無端到端實況**，要等 leader 下次掛止盈止損／條件單
（預期：follower 帳戶出現同型觸發單；不再有 `[未鏡射]` warn，除非該帳戶 env 設了 `false` 或遇到不支援的形狀）。
**現行開關語意**：未設＝開；關閉＝該帳戶 env 設 `COPY_MIRROR_TRIGGERS=false`＋重啟該 follower（值只有 `true` 不分大小寫算開，其他任何值含 `1`／`yes` 都算關）；**刪掉該行不會關**。
共用範本 `/etc/filet/follower.env.template` 改了只影響之後新啟用的帳戶，不影響已啟用者。全體緊急關閉＝三個 env 各加 `false` 後跑 `reload_follower.sh`，或回滾本次部署。
回滾＝把 `/tmp/t7bak-20261122/` 的五個檔 `install` 回原路徑再跑 `reload_follower.sh`（回到 `b7501ee`＝預設關；`f438b3…` 因 env 有 `true` 仍會是開，要一併關就還原其 env 備份；
`/tmp` 重開機會清，清掉後用 `git show b7501ee:<路徑>`）。

**2026-11-23 部署（commit `d225172`，16:50 UTC，十一檔熱修 over de4a816；跟單倍率分母改用交易所帳戶總值＋倍率鎖定）：** plan
`docs/superpowers/plans/2026-11-22-leader-equity-basis.md`、對帳／模擬／探針 `docs/superpowers/research/2026-11-22-leader-equity-basis-recon.md`。
事故：leader `0xfb9c…9760` 是 HL `unifiedAccount`，資金在現貨帳本；引擎拿 perp `accountValue`（空倉為 0、開倉後只是保證金）當倍率分母 →
2026-11-22 13:49Z `f438b3…` 被放大成開空 1.6788 BTC（帳戶 21 倍）後平回，3 分鐘 −$147.61；11-23 14:05–14:26Z 再發生（leader 減倉後 follower 反向加回）。
內容：(1) 分母＝`portfolio` 最後一點的帳戶總值（`HyperliquidAdapter.get_account_total`＋`copytrade/leader_equity.py`，所有帳戶模式一律）；讀不到／過期 180 秒／非正值且 leader 有曝險 → 該輪零交易動作＋critical
`leader_equity_unavailable`、心跳 `detail` 帶原因，絕不退回 perp `accountValue`；leader 無曝險時不擋 follower 收尾。(2) 倍率鎖定（`copytrade/scale_latch.py`）：leader 會被鏡射的永續倉位與掛單沒變時沿用上一次倍率；
重算時機＝leader 有動作、follower 資金設定或 leader 位址改變、follower 無倉位無掛單、引擎重啟後第一輪、槓桿上限生效且新倍率較小（只縮不放）。鎖定值只在記憶體。(3) leader 流量中性化改以帳戶總值為基準
（`get_ledger_flows(..., basis="total")`：`accountClassTransfer` 中性；其他呼叫端預設 `"perp"` 不變）。使用者確認：D1＝帳戶總值、倍率鎖定及其後果、波動權重在 leader 不動期間凍結。
驗證（部署前）：離線全套 3924 passed、ruff 0 錯；三輪 `reviewer` 審核後 0 Critical／0 Warning（每條存活變異都補了測試並由主線程親自重現轉紅）；主網唯讀探針 13 次比對全 PASS（recon §9）。
程序 §5.8i 多檔版：前提——`DEPLOYED_VERSION` 為 `de4a816`、正式機八個既有檔 md5 與 `de4a816` 逐位元一致、無維護旗標、無 `/tmp/spark-sync`、**leader 與三個 follower 皆無倉位無掛單**（16:49Z 查證；
有倉位時不得部署——重啟後第一輪會以新倍率市價縮倉）。main 先 ff 到 `d225172` 並 push → `git archive d225172` 打包十一個檔上傳 → md5 核對 → 既有八檔備份到 `/tmp/leqbak-20261123/`（root 700／600；
`leader_equity.py`、`scale_latch.py`、`scripts/leader_equity_probe.py` 是新檔無備份）→ 逐檔 `install -o root -g root -m 644` → `filet-engine` user import 驗算（`ReconcileState.scale_latch`、`CycleReport.skip_detail`、
`get_account_total`、`get_ledger_flows` 的 `basis`）＋`filet-api` user `import spark.publicapi.app, scripts.vault_preflight` → **在正式機以 `filet-engine` 實跑 `scripts.leader_equity_probe` 對三個白名單 leader：全 PASS、時間戳年齡 0.2–0.3 秒**
→ `reload_follower.sh` 16:50:28–34Z 滾動重啟三個 follower。`filet-api`／`filet-dashboard` 未重啟（磁碟上的共用模組已換新版，預設參數行為不變；下次重啟才載入）。→ `DEPLOYED_VERSION`=`d22517273def9e42c132960bef50fbc6517d9620`。
驗證（部署後）：三個 follower `active`、`NRestarts` 0；心跳 16:51:02Z 起連續重寫（`no_action`、`detail` 為 null）；重啟後 journal 零輸出；`filet_regression_check --http --ssh` **67/67 PASS**。
**主網開倉實況（17:09–17:15Z，recon §11）**：leader 開空 0.01 BTC（總值 $721）→ `f438b3…` −0.03249（算式 0.03248）、`f6b3e7…` −0.00144（算式 0.00145），21 秒內成交；倉位止盈、止損、條件進場單都在下一輪掛出；leader 停手後三輪 `no_action`、follower 掛單 oid 不變。驗算式：follower 數量÷leader 數量 ≈ follower 權益×使用率×波動權重÷leader 帳戶總值。
已知行為：每次重啟（含日後任何部署）第一輪會重算倍率，漂移超過 8% 時有一次調整——**有倉位時部署前先評估**。每個 follower 每輪多一次 `portfolio` 查詢（HL 權重 20）。
回滾＝把 `/tmp/leqbak-20261123/` 的八個檔 `install` 回原路徑（三個新檔可留著，無人 import）再跑 `reload_follower.sh`（回到 `de4a816`＝perp `accountValue` 當分母、無鎖定；`/tmp` 重開機會清，清掉後用 `git show de4a816:<路徑>`）。
回滾同樣要在無倉位時做。未處理（另案）：統一帳戶的 follower（`fd149b…`：引擎讀到本金 0、不跟單；plan 草稿 `docs/superpowers/plans/2026-11-23-unified-follower-equity.md`）、探索頁以 perp `accountValue` 算的指標。

**2026-12-24 部署（commit `daa9f74`，13:37–13:45 UTC，整包部署；代理授權到期監看＋換新金鑰續簽＋到期前 15 分鐘自動平倉停跟）：** plan
`docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`、營運查表 §5.8m、五輪審核報告 `docs/superpowers/research/2026-12-24-agent-expiry-review-round{1..5}.md`。
事故：2026-12-21 `0x438B…dce9` 的 HL 代理授權到期（具名代理不帶 `valid_until` 只有 90 天），引擎照常運轉、心跳 ok、零告警，兩天後客戶自己發現沒跟單。
內容：(1) 新授權一律帶 `valid_until`＝180 天減 1 小時；(2) 引擎每輪以鏈上 `extraAgents` 為準監看授權（到期前 14／7／3／1 天 warn、不在鏈上 critical、心跳新增 `agent` 區塊）；
(3) 到期前 15 分鐘走既有受控收尾（撤單＋reduce-only 全平＋鎖 `agent_expiry`），續簽後自動解鎖；(4) 續簽＝金鑰服務備一把新金鑰（`agent.next.key`）→ 客戶在儀表板簽一次 `approveAgent`（同名取代）→
API 親自查到鏈上才轉正 → 引擎進程內換簽章者，不重啟；(5) 儀表板「策略狀態」常駐到期日，剩 ≤30 天或已到期出現「重新授權」，錢包未連接／不在 Arbitrum 時按鈕改為「重新連接錢包」／「切換到 Arbitrum」。
使用者裁決：U1–U6（plan §2）；部署與「兩顆引擎一起升級」於 2026-12-24 同意（原話「看起來沒問題啊，部署上正式吧」）。
驗證（部署前）：離線全套 4205 passed、ruff 0 錯；前端 965 passed、typecheck 0 錯；五輪 `reviewer` 審核後 0 Critical／0 Warning；測試網整合測試（換金鑰全流程）1 passed；假錢包在本機正式 build 實走九個情境全過。
程序 §3.2＋§5.8m 第 5 節：前提——`DEPLOYED_VERSION` 為 `d225172`、無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 空、近 6 小時 sudo 記錄只有排程取樣、本機另兩個 session 屬 vault 專案且閒置。
main ff 到 `daa9f74` 並 push → 以該 commit 的乾淨 worktree 做第一段 rsync → **`diff -rq` 對正式機**：執行期程式碼的差異全部落在 `git diff d225172 daa9f74` 清單內，其餘只有歷次熱修沒帶上的測試檔／文件／探針腳本與 `web/package.json` 一行 script，正式機上沒有會被 `--delete` 刪掉的檔 →
備份 `/home/ubuntu/deploy-bak/pre-daa9f74-20261224.tgz`（`src`、`scripts`、`deploy`、`web/src`、`web/package.json`、`DEPLOYED_VERSION`；ubuntu 600）→ 第二段 rsync 13:37:01Z → chown／chmod（排除 `var/`；`uv.lock` mtime 不變、`var/filet` owner 不變、非 root 檔 0）→
依賴沒變，**未跑 `uv sync`、未跑 `npm ci`** → `filet-engine` user import 新模組 OK →
`filet-keysvc` 13:37:26Z（自 2026-07-27 以來第一次重啟）→ `filet-api` 13:37:29Z（2 秒後 `/api/public/stats` 200；兩個續簽端點未登入由 404 變 401；這次重啟同時讓 API 首次載入 11-22／11-23 熱修過的共用模組）→
**逐顆**重啟 follower 並各觀察三輪：`f438b3…` 13:37:43Z、`f6b3e7…` 13:40:44Z（沒有用 `reload_follower.sh`，為了每顆之間看完三輪）→ `web_build_swap.sh` 13:43:40–13:45:16Z（build 91 秒、BUILD_ID `7D3KYXJFdH4mfISzjckSa`→`04CbJUaShJwTxPKosLLDI`、健康檢查通過）→ `DEPLOYED_VERSION`=`daa9f742882cfb3042822118dd8e28435b3f0d1e`。
**有倉位下重啟的評估**（重啟第一輪會重算倍率）：leader `0xfb9c…9760` 空 0.02 BTC（帳戶總值 $516、最後成交 08:32Z）；`f438b3…` 空 0.07515（算式 0.07394，偏離 +1.6%）、`f6b3e7…` 空 0.00327（算式 0.00348，偏離 −6.0%），都在 8% 容許範圍內 → 重啟後兩顆三輪皆 `no_action`，倉位與 reduce-only 掛單張數不變。
驗證（部署後）：五個 unit `active`、`NRestarts` 0、`systemctl --failed` 空；兩顆心跳 `agent.known=true`、`status=authorized`、`address` 與鏈上一致（`f438b3…`：`0x8497…2a67`，到期 2027-06-21T19:24:40Z；`f6b3e7…`：`0x9d3e…9a71`，到期 2026-12-27T14:45:09Z）；
follower journal warning 0 則、API／keysvc 無 Traceback；bundle 內含新文案；對外 `/`、`/dashboard`、`/settings`、`/strategies`、`/explore` 皆 200；`filet_regression_check --http --ssh` **67/67 PASS**。
`f6b3e7…` 啟動時剩 3.04 天，引擎的告警去重檔記為已發到期提醒（`agent_alerts.json` 的 `sent: [7, 14]`；送出成功才會記入，Telegram 端是否收到未另外核對）；之後還會在剩 3 天、1 天各發一則。
**未驗證**：真實錢包擴充套件（MetaMask／Rabby）在正式站按「重新授權」的全流程、主網上的實際換金鑰續簽（只有測試網）；第一位續簽的客戶就是主網首例，屆時照 §5.8m 第 4 節核對鏈上位址、金鑰檔與心跳。
已知待觀察：`f6b3e7…` 若未在 2026-12-27 14:30 UTC 前續簽會自動平倉停跟（U5 的預期行為）；`agent_expiry` 鎖期間既有兩則 TG 訊息文字仍寫人工處理（§5.8m 第 8 節，未改）；正式機沒有 `jq`（§5.8m 第 4 節已加註）。

**2026-12-26 部署（commit `dbacc52`，14:30–14:38 UTC，七檔熱修 over `daa9f74`；到期鎖定期間的 Telegram 訊息改為「確認清空後每日一則、最多三則」）：** plan
`docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`（U8、Task 11 至 11-fix4、裁決 R22–R28）、營運查表 §5.8m 第 3、4(d)、8 節、五輪審核報告
`docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round{1,2,3}.md`、`2026-12-26-agent-expiry-lock-alerts-review-round{4,5}.md`。
內容：(1) `agent_expiry` 鎖完成後，引擎每輪以唯讀、嚴格檢查格式的 `HyperliquidAdapter.account_is_flat`（先讀掛單、後讀部位）問交易所；**連續 3 輪、每次相隔至少 30 秒**都讀到無永續部位且無掛單，
才寫標記檔 `var/copytrade/agent_expiry_flat.json`（綁定鎖檔 `tripped_at`）。(2) 標記寫入後：每 15 分鐘的 `tripped`／`rearm_blocked:agent_expiry` 兩則不再發，`agent_unauthorized` 每天一則、最多三則，
文字改為「到期前已自動平倉並停止跟單（已向交易所確認無永續部位、無掛單）…重新授權後會自動恢復，不需人工處理」。(3) 確認進行中、鎖檔無殘留旗標時，觸發後 300 秒內先不發那兩則。
(4) 讀不到、格式不對、仍有部位或掛單、標記寫不進去、沒有這種鎖——一律維持改動前的訊息（每 15 分鐘兩則、`agent_unauthorized` 不設上限、文字「既有部位無人管理」）。
`trip()` 的動作順序、`get_positions`／`get_open_orders`、下單與倍率路徑零改動；沒有新增任何交易所寫入。
驗證（部署前）：離線全套 4440 passed, 43 deselected、ruff 0 錯；五輪 `reviewer` 審核後 0 Critical／0 Warning（每一輪的 Critical 都由主線程親自重現、修後重跑翻轉；最終版主線程 18 個變異全被抓到）；
`account_is_flat` 對主網真實回應形狀核對（唯讀公開端點）：兩個 follower 與 leader 回「非清空」、未用過的位址回「清空」。
程序 §5.8i 多檔版：前提——`DEPLOYED_VERSION` 為 `daa9f74`、正式機七個檔 md5 與 `daa9f74` 逐位元一致、無維護旗標、無 `/tmp/spark-sync`、`systemctl --failed` 空、本機另兩個 session 屬 vault 專案且閒置、
兩個 follower 的授權剩餘皆遠大於 15 分鐘（`f438b3…` 2027-06-21、`f6b3e7…` 剩 24.3 小時）。main 先 ff 到 `dbacc52` 並 push → `git archive dbacc52` 打包七個檔上傳 → md5 核對 →
原七檔備份到 `/home/ubuntu/deploy-bak/pre-dbacc52-20261225/`（root 700，含原 `DEPLOYED_VERSION`）→ `install -o root -g root -m 644` → md5 與 import 驗算 → 逐顆 `systemctl restart`。
有倉位下的倍率偏離評估：`f438b3…` +1.5%、`f6b3e7…` −6.4%（皆 <8%，重啟第一輪不調倉）。
重啟：`f438b3…` 14:30:22Z、`f6b3e7…` 14:34:25Z；各看四輪心跳皆 `no_action`、`killswitch_tripped=false`、`agent.status=authorized` 且位址與鏈上一致；重啟前後兩顆的部位（BTC −0.07515／−0.00327）與掛單各 1 張不變；
journal 無 warning 以上輸出；`filet_regression_check --http --ssh` **67/67 PASS**。`filet-api`／`filet-keysvc`／`filet-dashboard` **未重啟**（本次改動只影響引擎；API 進程記憶體裡仍是 `daa9f74` 的同名模組，
下次重啟才載入新版——新版對 API 用到的函式只有新增、沒有改動）。`deploy/RUNBOOK.md`、tests、docs 未推上正式機。
事故備註：2026-12-25 18:10Z 第一次執行時，備份完成後的核對指令 `cd` 進不了 root 700 的備份目錄而中止（`set -e`），**新檔當時沒有安裝**、正式機維持 `daa9f74`；隔約 20 小時、重新確認正式機與倉位皆未變後才續做。
回滾＝把備份目錄的七個檔 `sudo install -o root -g root -m 644` 回原路徑、還原 `DEPLOYED_VERSION`，再逐顆重啟 follower（⚠️ 有倉位先評估倍率偏離）；若已有 `agent_expiry_flat.json`，舊版不讀它、留著無害。
**未驗證**：標記檔／三則上限流程在主網的端到端實況（只有測試替身＋回應形狀核對）——首例預期是 `f6b3e7…`：若未在 **2026-12-27 14:30 UTC** 前續簽，引擎會自動平倉停跟，
約兩分鐘後應出現標記檔與一行 warning「到期鎖清空標記已寫入…」，14:45 UTC 起 `agent_unauthorized` 每天一則共三則（核對方式見 §5.8m 第 8 節）。Telegram 實際送達未驗證。
已知限制（plan §7）：客戶自己在同一錢包留有現貨掛單時永遠判為未清空（維持每 15 分鐘提醒）；交易所查詢節點連續落後超過約兩分鐘時三次讀取仍可能全部過期（推測，未觀測）；
交易路徑上 `get_positions` 的寬鬆解析（2xx 但非帳戶資料時回空清單）是既有問題，本次未處理、需另案。
回滾＝本機 `git worktree add <暫存> 2f77e8e` 後照 §3.2 兩段 rsync（或解 `/home/ubuntu/deploy-bak/pre-daa9f74-20261224.tgz` 回 `/opt/filet/spark`）→ 重啟 keysvc、api、逐顆 follower → `web_build_swap.sh --rollback`（`.next-prev` 還在時）。
⚠️ 回滾前先確認**沒有客戶已經用儀表板續簽**（`/etc/filet/keys/<id>/` 有 `agent.next.key` 或 `agent.key.retired-*`＝已換過金鑰）：舊版引擎只讀 `agent.key`、不監看授權，換過金鑰的帳號回滾後要逐一核對 `agent.key` 位址在鏈上；有倉位時同樣先評估倍率重算。
