import discord
from discord.ext import commands, tasks
from flask import Flask
from threading import Thread
import os
import logging
import asyncio
from datetime import datetime

TOKEN = os.environ['DISCORD_TOKEN']
MAN_CHANNEL_ID = int(os.environ.get('MAN_CHANNEL_ID', '0'))
WOMAN_CHANNEL_ID = int(os.environ.get('WOMAN_CHANNEL_ID', '0'))
OWNER_ID = int(os.environ.get('OWNER_ID', '0'))

# 自動キック対象ロールID
MALE_ROLE_ID = 1506177440932823122
FEMALE_ROLE_ID = 1506177520683192480

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)-8s %(message)s')
log = logging.getLogger(__name__)

# ─── Flask キープアライブ ────────────────────────────────────────────
flask_app = Flask(__name__)

@flask_app.route('/')
def home():
    return 'Bot is running!'

def run_flask():
    port = int(os.environ.get('PORT', 8000))
    flask_app.run(host='0.0.0.0', port=port)

# ─── Discord Bot ─────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)

# 部屋管理用 {チャンネルID: {"owner": 管理者ID, "allowed": [許可されたユーザーID]}}
rooms = {}

# 裏個室管理用（独立） {チャンネルID}
private_rooms = set()

# 自動キック予約タスク管理 {guild_id: asyncio.Task}
autokick_tasks: dict[int, asyncio.Task] = {}


# ─── ノック承認（非Persistent：実行時のコンテキストが必要） ──────────

class KnockView(discord.ui.View):
    def __init__(self, member, channel):
        super().__init__(timeout=60)
        self.member = member
        self.channel = channel

    @discord.ui.button(label="許可する", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.channel.id not in rooms:
            await interaction.response.send_message("この部屋はすでに削除されています。", ephemeral=True)
            return
        if interaction.user.id != rooms[self.channel.id]["owner"]:
            await interaction.response.send_message("管理者のみが許可できます。", ephemeral=True)
            return
        rooms[self.channel.id]["allowed"].append(self.member.id)
        await interaction.response.send_message(
            f"{self.member.name} さんの入室を許可しました！", ephemeral=True
        )
        await self.channel.send(f"{self.member.mention} さん、入室を許可されました！VCに入り直してください。")


# ─── プロフィール機能 ────────────────────────────────────────────────

class ProfileModal(discord.ui.Modal):
    def __init__(self, gender, message=None):
        super().__init__(title=f"{gender}プロフィール入力")
        self.gender = gender
        self.message = message

        self.basic = discord.ui.TextInput(
            label="1.基本(氏名・年齢・属性S/N/M)",
            placeholder="例：たろう、25歳、N",
            default=self.get_val(0) if message else None,
            style=discord.TextStyle.short
        )
        self.activity = discord.ui.TextInput(
            label="2.活動(趣味・主な活動時間帯)",
            placeholder="例：ゲーム、22時〜2時",
            default=self.get_val(1) if message else None,
            style=discord.TextStyle.paragraph
        )
        self.contact = discord.ui.TextInput(
            label="3.連絡(フレ申・DM・エロイプの可否)",
            placeholder="例：フレ◎、DM○、エロイプ△",
            default=self.get_val(2) if message else None,
            style=discord.TextStyle.short
        )
        self.nsfw = discord.ui.TextInput(
            label="4.性的(時間帯・好き・苦手な嗜好)",
            placeholder="例：深夜帯、拘束が好き、痛いのは苦手",
            default=self.get_val(3) if message else None,
            style=discord.TextStyle.paragraph
        )
        self.pr = discord.ui.TextInput(
            label="5.自己PR",
            placeholder="よろしくお願いします！",
            default=self.get_val(4) if message else None,
            style=discord.TextStyle.paragraph
        )

        for item in [self.basic, self.activity, self.contact, self.nsfw, self.pr]:
            self.add_item(item)

    def get_val(self, index):
        try:
            return self.message.embeds[0].fields[index].value
        except (IndexError, AttributeError):
            return None

    async def on_submit(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title=f"【{self.gender}プロフィール】",
            description=f"投稿者: {interaction.user.mention}",
            color=discord.Color.blue() if self.gender == "男性" else discord.Color.red()
        )
        embed.add_field(name="氏名・年齢・属性", value=self.basic.value, inline=False)
        embed.add_field(name="趣味・活動時間", value=self.activity.value, inline=False)
        embed.add_field(name="連絡設定(フレ/DM/エロ)", value=self.contact.value, inline=False)
        embed.add_field(name="性的嗜好(時間/好/苦)", value=self.nsfw.value, inline=False)
        embed.add_field(name="自己PR", value=self.pr.value, inline=False)
        embed.add_field(name="セーフワード", value="エンド統一", inline=False)

        if self.message:
            await self.message.edit(embed=embed)
            await interaction.response.send_message("プロフィールを更新しました！", ephemeral=True)
        else:
            target_id = MAN_CHANNEL_ID if self.gender == "男性" else WOMAN_CHANNEL_ID
            channel = bot.get_channel(target_id)
            if channel:
                await channel.send(embed=embed, view=EditButtonView(self.gender))
                await interaction.response.send_message(
                    f"{channel.mention} にプロフィールを投稿しました！", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "エラー：チャンネルが見つかりません。MAN_CHANNEL_ID / WOMAN_CHANNEL_ID を設定してください。",
                    ephemeral=True
                )


class EditButtonView(discord.ui.View):
    """Persistent View: custom_id に性別を埋め込む"""
    def __init__(self, gender):
        super().__init__(timeout=None)
        self.gender = gender
        btn = discord.ui.Button(
            label="このプロフィールを編集する",
            style=discord.ButtonStyle.success,
            custom_id=f"edit_profile_{gender}"
        )
        btn.callback = self._edit_callback
        self.add_item(btn)

    async def _edit_callback(self, interaction: discord.Interaction):
        gender = interaction.data['custom_id'].replace('edit_profile_', '')
        if f"<@{interaction.user.id}>" not in interaction.message.embeds[0].description:
            await interaction.response.send_message(
                "自分のプロフィールしか編集できません。", ephemeral=True
            )
            return
        await interaction.response.send_modal(ProfileModal(gender, message=interaction.message))


class StartView(discord.ui.View):
    """Persistent View: プロフィール作成パネル"""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="男性プロフィール作成", style=discord.ButtonStyle.success, custom_id="start_profile_男性")
    async def man_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileModal("男性"))

    @discord.ui.button(label="女性プロフィール作成", style=discord.ButtonStyle.success, custom_id="start_profile_女性")
    async def woman_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ProfileModal("女性"))


@bot.command()
async def setup(ctx):
    """プロフィール作成を開始するメッセージを送るコマンド"""
    embed = discord.Embed(
        title="プロフィール作成",
        description="下のボタンを押してプロフィールを作成してください。",
        color=discord.Color.purple()
    )
    await ctx.send(embed=embed, view=StartView())


# ─── VC作成機能 ──────────────────────────────────────────────────────

class VCView(discord.ui.View):
    """Persistent View: 通常VC作成パネル"""
    def __init__(self):
        super().__init__(timeout=None)

    async def create_voice(self, interaction: discord.Interaction, limit: int):
        guild = interaction.guild
        category = discord.utils.get(guild.categories, name="VC作成所")
        male_role = discord.utils.get(guild.roles, name="男性")
        female_role = discord.utils.get(guild.roles, name="女性")

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, connect=True)
        }
        if male_role:
            overwrites[male_role] = discord.PermissionOverwrite(view_channel=True, connect=True)
        if female_role:
            overwrites[female_role] = discord.PermissionOverwrite(view_channel=True, connect=True)

        channel = await guild.create_voice_channel(
            name=f"VC {limit}人部屋",
            user_limit=limit,
            category=category,
            position=interaction.channel.position + 1,
            overwrites=overwrites
        )
        rooms[channel.id] = {"owner": interaction.user.id, "allowed": []}
        await interaction.response.send_message(
            f"{limit}人部屋を作成しました！（男性・女性ロールの方のみ表示されます） {channel.mention}",
            ephemeral=True
        )

    @discord.ui.button(label="3人部屋作成", style=discord.ButtonStyle.success, custom_id="vc_create_3")
    async def btn_3(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.create_voice(interaction, 3)

    @discord.ui.button(label="4人部屋作成", style=discord.ButtonStyle.success, custom_id="vc_create_4")
    async def btn_4(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.create_voice(interaction, 4)


@bot.command()
async def vcsetup(ctx):
    """VCパネルを設置するコマンド"""
    embed = discord.Embed(
        title="ボイスチャンネル作成",
        description="下のボタンを押してボイスチャンネルを作成してください。\n誰もいなくなると自動で削除されます。",
        color=discord.Color.green()
    )
    await ctx.send(embed=embed, view=VCView())


# ─── 裏個室機能 ──────────────────────────────────────────────────────

class UrashitsuView(discord.ui.View):
    """Persistent View: 裏個室作成パネル"""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="裏個室作成", style=discord.ButtonStyle.success, custom_id="ura_create")
    async def create_private(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        category = discord.utils.get(guild.categories, name="VC作成所")
        male_role = discord.utils.get(guild.roles, name="男性")
        female_role = discord.utils.get(guild.roles, name="女性")

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, connect=True)
        }
        if male_role:
            overwrites[male_role] = discord.PermissionOverwrite(view_channel=True, connect=True)
        if female_role:
            overwrites[female_role] = discord.PermissionOverwrite(view_channel=True, connect=True)

        channel = await guild.create_voice_channel(
            name="裏個室",
            user_limit=2,
            category=category,
            overwrites=overwrites
        )
        private_rooms.add(channel.id)
        await interaction.response.send_message(
            f"裏個室を作成しました！ {channel.mention} に参加してください。\n2人揃った瞬間に完全非公開になります。",
            ephemeral=True
        )


@bot.command()
async def urashitsu(ctx):
    """裏個室作成パネルを設置するコマンド"""
    embed = discord.Embed(
        title="裏個室作成",
        description="ボタンを押すと2人用の個室VCを作成します。\n2人揃った瞬間に完全非公開になります。",
        color=discord.Color.dark_red()
    )
    await ctx.send(embed=embed, view=UrashitsuView())


# ─── 自動キック機能 ──────────────────────────────────────────────────

async def _do_autokick(ctx, target_time: datetime):
    """autokick の実処理（Task として実行されキャンセル可能）"""
    delay = (target_time - datetime.now()).total_seconds()
    await asyncio.sleep(delay)

    guild = ctx.guild
    male_role = guild.get_role(MALE_ROLE_ID)
    female_role = guild.get_role(FEMALE_ROLE_ID)

    if not male_role or not female_role:
        await ctx.channel.send("エラー：指定されたロールが見つかりませんでした。")
        return

    kicked_count = 0
    kicked_names = []
    for member in guild.members:
        if male_role in member.roles or female_role in member.roles:
            try:
                await member.kick(reason="イベント終了による自動キック")
                kicked_count += 1
                kicked_names.append(member.name)
                log.info('自動キック: %s', member.name)
            except discord.Forbidden:
                log.warning('キック権限なし: %s', member.name)

    if kicked_count > 0:
        await ctx.channel.send(
            f"イベント終了処理完了。\n合計 {kicked_count} 名をキックしました。\n対象者: {', '.join(kicked_names)}"
        )
    else:
        await ctx.channel.send("イベント終了処理完了。対象者はいませんでした。")

    autokick_tasks.pop(ctx.guild.id, None)


@bot.command()
@commands.has_permissions(administrator=True)
async def autokick(ctx, date: str, time: str):
    """
    指定日時に男性/女性ロール保持者を自動キックするコマンド
    使用例: !autokick 2026/06/10 20:00
    """
    if ctx.guild.id in autokick_tasks:
        await ctx.send("すでに予約が入っています。`!autokickcancel` でキャンセルしてから再予約してください。")
        return

    try:
        target_time = datetime.strptime(f"{date} {time}", "%Y/%m/%d %H:%M")
    except ValueError:
        await ctx.send("エラー：日付形式は `YYYY/MM/DD HH:MM` で指定してください。\n例: `!autokick 2026/06/10 20:00`")
        return

    if (target_time - datetime.now()).total_seconds() < 0:
        await ctx.send("エラー：過去の時間は指定できません。")
        return

    task = asyncio.create_task(_do_autokick(ctx, target_time))
    autokick_tasks[ctx.guild.id] = task
    await ctx.send(f"予約完了: `{date} {time}` に男性・女性ロール保持者をキックします。\nキャンセルするには `!autokickcancel` を使ってください。")


@autokick.error
async def autokick_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("このコマンドは管理者のみ使用できます。")
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("引数が足りません。\n使い方: `!autokick YYYY/MM/DD HH:MM`\n例: `!autokick 2026/06/10 20:00`")
    else:
        log.error('autokick エラー: %s', error)


@bot.command()
@commands.has_permissions(administrator=True)
async def autokickcancel(ctx):
    """予約中の自動キックをキャンセルするコマンド"""
    task = autokick_tasks.pop(ctx.guild.id, None)
    if task is None:
        await ctx.send("現在、予約中の自動キックはありません。")
        return
    task.cancel()
    await ctx.send("自動キックの予約をキャンセルしました。")
    log.info('autokick キャンセル: guild=%s', ctx.guild.id)


@autokickcancel.error
async def autokickcancel_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("このコマンドは管理者のみ使用できます。")


# ─── ステータス表示 ───────────────────────────────────────────────────

@bot.command()
async def status(ctx):
    """現在のVC・裏個室・autokick予約状況をembedで表示"""
    guild = ctx.guild
    embed = discord.Embed(
        title="🤖 ボット稼働状況",
        color=discord.Color.green(),
        timestamp=discord.utils.utcnow()
    )

    # ── 通常VCルーム ──────────────────────────────────────────────────
    if rooms:
        lines = []
        for ch_id, info in rooms.items():
            channel = guild.get_channel(ch_id)
            owner = guild.get_member(info["owner"])
            if channel:
                member_count = len(channel.members)
                limit = channel.user_limit or "∞"
                owner_name = owner.display_name if owner else f"ID:{info['owner']}"
                lines.append(f"🔊 {channel.mention} `{member_count}/{limit}` — 管理者: {owner_name}")
        embed.add_field(
            name=f"通常VCルーム（{len(lines)}件）",
            value="\n".join(lines) if lines else "なし",
            inline=False
        )
    else:
        embed.add_field(name="通常VCルーム", value="現在アクティブなルームはありません", inline=False)

    # ── 裏個室 ────────────────────────────────────────────────────────
    if private_rooms:
        lines = []
        for ch_id in private_rooms:
            channel = guild.get_channel(ch_id)
            if channel:
                member_count = len(channel.members)
                lines.append(f"🔒 {channel.mention} `{member_count}/2`")
        embed.add_field(
            name=f"裏個室（{len(lines)}件）",
            value="\n".join(lines) if lines else "なし",
            inline=False
        )
    else:
        embed.add_field(name="裏個室", value="現在アクティブな部屋はありません", inline=False)

    # ── autokick予約 ──────────────────────────────────────────────────
    task = autokick_tasks.get(guild.id)
    if task and not task.done():
        embed.add_field(
            name="⏰ 自動キック",
            value="予約中 — `!autokickcancel` でキャンセル可能",
            inline=False
        )
    else:
        embed.add_field(name="⏰ 自動キック", value="予約なし", inline=False)

    # ── ハートビート ──────────────────────────────────────────────────
    latency_ms = round(bot.latency * 1000)
    embed.add_field(name="📡 レイテンシ", value=f"`{latency_ms} ms`", inline=True)
    embed.add_field(name="🔁 接続状態", value="✅ オンライン", inline=True)

    embed.set_footer(text=f"深淵ノ妖狐 | purauthia")
    await ctx.send(embed=embed)


# ─── VC状態管理 ──────────────────────────────────────────────────────

@bot.event
async def on_voice_state_update(member, before, after):
    # ── 裏個室の処理 ──────────────────────────────────────────────────
    if after.channel and after.channel.id in private_rooms:
        if len(after.channel.members) == 2:
            await after.channel.edit(overwrites={
                after.channel.guild.default_role: discord.PermissionOverwrite(view_channel=False)
            })
            await after.channel.send("2人揃ったので、この部屋を完全非公開にしました。")

    if before.channel and len(before.channel.members) == 0:
        if before.channel.id in private_rooms:
            await before.channel.delete()
            private_rooms.discard(before.channel.id)

    # ── 通常VC（vcsetup）の処理 ────────────────────────────────────────
    if before.channel and len(before.channel.members) == 0 and before.channel.id in rooms:
        await before.channel.delete()
        del rooms[before.channel.id]

    if after.channel and after.channel.id in rooms:
        room = rooms[after.channel.id]
        if member.id != room["owner"] and member.id not in room["allowed"]:
            await member.move_to(None)
            await after.channel.send(
                f"{member.mention} さんが入室を希望しています！",
                view=KnockView(member, after.channel)
            )


# ─── ハートビート（接続維持） ────────────────────────────────────────

@tasks.loop(minutes=30)
async def heartbeat():
    """30分ごとにDiscord APIへpingして接続を維持する"""
    latency_ms = round(bot.latency * 1000)
    log.info('♡ ハートビート: レイテンシ %d ms', latency_ms)

@heartbeat.before_loop
async def before_heartbeat():
    await bot.wait_until_ready()


# ─── 起動 ────────────────────────────────────────────────────────────

@bot.event
async def on_message(message):
    if message.author.bot:
        return
    message.content = message.content.strip('\u2060\u200b\u200c\u200d\ufeff')

    # ── オーナーDMからの「起きて」検知 ────────────────────────────────
    if (
        isinstance(message.channel, discord.DMChannel)
        and message.author.id == OWNER_ID
        and message.content.strip() == "起きて"
    ):
        latency_ms = round(bot.latency * 1000)
        active_rooms = len(rooms)
        active_private = len(private_rooms)
        task = autokick_tasks.get(next(iter([g.id for g in bot.guilds]), None))
        kick_status = "予約中" if (task and not task.done()) else "予約なし"

        lines = [
            f"✅ **起きてます！**",
            f"",
            f"📡 レイテンシ: `{latency_ms} ms`",
            f"🔊 通常VCルーム: `{active_rooms} 件`",
            f"🔒 裏個室: `{active_private} 件`",
            f"⏰ 自動キック: `{kick_status}`",
            f"🕐 確認時刻: `{datetime.now().strftime('%Y/%m/%d %H:%M:%S')}`",
        ]
        await message.channel.send("\n".join(lines))
        log.info('オーナーDM「起きて」受信 → ステータス返信')
        return

    await bot.process_commands(message)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    log.error('コマンドエラー [%s]: %s: %s', ctx.command, type(error).__name__, error)


@bot.event
async def on_disconnect():
    log.warning('Discord から切断されました。再接続を試みます...')


@bot.event
async def on_resumed():
    log.info('Discord セッションを再開しました。')


@bot.event
async def on_ready():
    log.info('ログイン完了: %s (ID: %s)', bot.user, bot.user.id)

    # ── Persistent View を全て再登録（古いボタンも含めて対応） ──────────
    views = [
        ('StartView',           StartView()),
        ('EditButtonView(男性)', EditButtonView("男性")),
        ('EditButtonView(女性)', EditButtonView("女性")),
        ('VCView',              VCView()),
        ('UrashitsuView',       UrashitsuView()),
    ]
    for name, view in views:
        try:
            bot.add_view(view)
            log.info('  ✓ %s 登録完了', name)
        except Exception as e:
            log.error('  ✗ %s 登録失敗: %s', name, e)

    if not heartbeat.is_running():
        heartbeat.start()

    log.info('接続中のサーバー:')
    for guild in bot.guilds:
        log.info('  - %s (ID: %s)', guild.name, guild.id)


if __name__ == '__main__':
    flask_thread = Thread(target=run_flask, daemon=True)
    flask_thread.start()
    bot.run(TOKEN, reconnect=True)



