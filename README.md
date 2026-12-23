<samp>
<p align="center">
<img src="./images/takohachi_w_senjafuda.png" width="250px">
</p>

# <p align="center">🐙 Takohachi 🐙</p>

<p align="center">
<a href="https://github.com/search?q=repo%3Apistachiostudio%2Ftakohachi++language%3APython&type=code"><img alt="GitHub top language" src="https://img.shields.io/github/languages/top/pistachiostudio/takohachi"></a>
<a href="https://github.com/pistachiostudio/takohachi/actions/workflows/ci.yml"><img alt="GitHub Workflow Status" src="https://github.com/pistachiostudio/takohachi/actions/workflows/ci.yml/badge.svg"></a>
<a href="https://github.com/charliermarsh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/charliermarsh/ruff/main/assets/badge/v2.json" alt="Ruff" style="max-width:100%;"></a>
<a href="https://github.com/pistachiostudio/takohachi/issues"><img alt="GitHub issues" src="https://img.shields.io/github/issues/pistachiostudio/takohachi"></a>
<a href="https://discord.gg/pistachiogaming"><img alt="Discord" src="https://img.shields.io/discord/731366036649279518"></a>
<a href="https://open.vscode.dev/pistachiostudio/takohachi"><img alt="open in vscode" src="https://img.shields.io/badge/codes-open%20in%20VSCode-blue"></a>
</p>
<p align="center">Takohachi is useless Discord bot.<br>But he has romance.</p>


## 🐙 About

これは[ピスタチオゲーム部親睦会](https://discord.gg/HzjVPFUuwx)というDiscordサーバーのためのユースレスBotです。

Python 3.12 と [discord.py](https://github.com/Rapptz/discord.py) で作られていて、依存関係は [uv](https://docs.astral.sh/uv/) で管理しています。

## ⚙ Functions

コマンドと機能の一覧は [src/cogs/README.md](./src/cogs/README.md) を参照してください。

## 🛠 Development

[uv](https://docs.astral.sh/uv/)(An extremely fast Python package and project manager, written in Rust.)を使います。

```bash
# 依存関係のインストール
$ uv sync

# テスト
$ uv run pytest tests

# Lint / Format (ruff など)
$ uv run pre-commit run --all-files
```

`main` への push と Pull Request では、[CI](./.github/workflows/ci.yml) が `pre-commit` と `pytest` を実行します。

## 🚄 Auto deployment on Railway

Takohachi は現在 [Railway](https://railway.app/) にデプロイされている。

- `main` ブランチへの push をトリガーに、Railway 側の連携によって自動でビルド・デプロイされる。
- ビルドはリポジトリの [Dockerfile](./Dockerfile) を使用。
- 環境変数は Railway プロジェクトの Variables で管理する（一覧は下記「Create `.env` file」を参照）。

```mermaid
flowchart LR

Z(Codes)
B(main<br>branch)
C(Docker Build)
D[(SQLite)]
I(Env Vars)
J(((Discord)))

subgraph Local
Z
end

subgraph GitHub
B
end

subgraph Railway
C
D
I
end

Z -- Push --> B
B -- Auto deploy --> C
I -- inject --> C
C o--o D
C <--> J
```

## 🔍 PR Environments (プレビュー環境)

Pull Request を作成すると、Railway が自動でテスト用の環境とテスト用 Bot を立ち上げる。PR をクローズ/マージすると環境は自動で削除される。

- PR 環境の環境変数は `pr-base` 環境（`production` を複製し、`TOKEN` のみテスト用 Bot のトークンに差し替えたテンプレート環境）をベースにコピーされる。
- `TOKEN` 以外（`GUILD_ID` やチャンネル/VC ID 等）は本番と共通のため、テスト用 Bot は本番と同じ Discord サーバー・チャンネルで動作する。
- `pr-base` の変数を更新しても、既存の PR 環境には反映されない（コピーはPR環境の作成時のみ行われる）。反映するには PR 環境を作り直す（PR を close → reopen 等）。
- wt_task や autodelete などの定期実行タスクは PR 環境でも動作し、本番と重複投稿する可能性がある(現時点では許容)。ただし、クイズの自動出題は本番だけで行う(PR 環境での確認には、本番では使えないテスト用コマンド `/quizpost` を使う)。
- PR クローズ時に、GitHub 側に残る Deployments レコードを [cleanup-pr-environment.yml](./.github/workflows/cleanup-pr-environment.yml) が自動で inactive 化・削除する。

## 🐳 Local Development with Docker

Railway 上の本番環境とは別に、ローカルでも同じ Dockerfile を使って動作確認ができる。

### 1. Clone this repository

```bash
$ git clone https://github.com/pistachiostudio/takohachi.git
```

### 2. Create `.env` file on the root directory

```bash
# Discord
TOKEN=''
PREFIX='!!'                 # '!!' のときだけ本番用 Cog(定期実行タスクなど)を読み込む
GUILD_ID=''
REBOOT_LOG_CHANNEL_ID=''    # 起動時に "Rebooting..." を投稿するチャンネル
INU_VC_ID=''
NEKO_VC_ID=''
KAME_VC_ID=''
KYORYU_VC_ID=''

# Google (スプレッドシート / Drive)
CLIENT_SECRET=''            # スプレッドシート用のサービスアカウント認証情報 JSON の中身(ファイルには書き出さず、メモリ上で読み込む)
DRIVE_FOLDER_ID=''
DRIVE_OAUTH_CLIENT_ID=''       # save_image の Drive アップロード用 OAuth クライアント
DRIVE_OAUTH_CLIENT_SECRET=''
DRIVE_OAUTH_REFRESH_TOKEN=''   # scripts/get_drive_refresh_token.py で取得
CARDCOUNT_KEY=''
DIC_KEY=''
SSLADD_KEY=''

# External APIs
GEMINI_API_KEY=''           # 朝の雑学・クイズの生成と検証、/dic のあいまい検索 (Gemini / Gemini Decision)
ANTHROPIC_API_KEY=''        # クイズの月間まとめの寸評 (Claude)。なければ Gemini で書く
SPOTIFY_CLIENT_ID=''
SPOTIFY_CLIENT_SECRET=''
VALORANT_TOKEN=''           # HenrikDev API
```

### 3. Run

```bash
$ docker compose up -d
```

SQLite のDBとログは、それぞれ `./data/` と `./logs/` に保存される。

[Makefile](./Makefile) に `make up`(再ビルドして起動)、`make logs`、`make restart` などのショートカットもある。

🔫 Yeah_bot_is_on_ready!!

## 🎨 Icons
| by [Go Inagaki](https://hodwn.com/go-inagaki/)                                                                                 | by [Imoya](https://twitter.com/arakudai2)                                                                                      |
| ------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| <img src="./images/icon_tako_hachi_BG_less.png" width="500px"> | <img src="./images/imo_takohachi_bgless.png" width="500px"> |


## 🐕 Pistachio Studio

川崎のヒップホップ/録音/プロデューサーチーム。ヒップホップクルー = [CBS](https://youtu.be/A3oshdbRbBI)とそのバックバンドChicken Is Niceを中心に15年以上活動中。
全員30超え、仕事あり、家庭あり、ガキもあり、ペットもあり、かなり限界ながらも活動中。
[chelmico](https://www.youtube.com/watch?v=76sNmqMzUuI)というラップユニットの裏方や、シンガーソングライター [iri](https://www.youtube.com/watch?v=3WlOZTy072k)のプロデュースなどもやっています。
[**ピスタチオゲーム部親睦会**](https://discord.gg/6XbCyRF)はPistachio Studioのメンバーが中心となって発足したエンジョイゲームコミュニティです。

## 🔗 Links

- [Pistachio Studio home](https://pistachiostudio.net/)
- [Instagram](http://instagram.com/pistachiostudio)
- [Twitter](https://twitter.com/pstchstd)
- [YouTube](https://www.youtube.com/c/pistachiostudiokngw)
- [Soundcloud](https://soundcloud.com/pistachio-studio)
- [Spotify Playlist](https://open.spotify.com/user/2wf7ulo34ef46fu3awnq984wj?si=mm3fQfatR1OF2Kgr_uieGw)

## 🤝 License

Takohachi is released under the MIT license.
©2024 Pistachio Gaming & Pistachio Studio.

</samp>
