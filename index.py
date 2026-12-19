import discord
from discord.ext import commands, tasks
from discord import app_commands
from dotenv import load_dotenv
import os
import sqlite3
import time
import datetime
import traceback
import json
import re
import secrets
import aiohttp

# ---------- 버전 정보 ----------
BOT_VERSION = "1.10.0"

# ---------- 기본 설정 ----------
dotenv_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
load_dotenv(dotenv_path)
TOKEN = os.getenv("DISCORD_TOKEN")
MC_WEBHOOK_URL = (os.getenv("MC_WEBHOOK_URL") or "").strip()  # 마인크래프트 연동용 비공개 채널 웹후크

intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# ---------- 데이터베이스 ----------
conn = sqlite3.connect("points.db")
cur = conn.cursor()
cur.execute("""CREATE TABLE IF NOT EXISTS points (
    user_id INTEGER PRIMARY KEY, points INTEGER DEFAULT 0)""")

cur.execute("PRAGMA table_info(bets)")
existing_columns = [row[1] for row in cur.fetchall()]

if not existing_columns:
    cur.execute("""CREATE TABLE bets (
        bet_id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT,
        option_a TEXT,
        option_b TEXT,
        status TEXT DEFAULT 'open',
        channel_id INTEGER,
        message_id INTEGER,
        created_at INTEGER,
        creator_id INTEGER,
        duration_seconds INTEGER DEFAULT 180)""")
else:
    if "option_a" not in existing_columns:
        cur.execute("ALTER TABLE bets ADD COLUMN option_a TEXT DEFAULT '성공'")
    if "option_b" not in existing_columns:
        cur.execute("ALTER TABLE bets ADD COLUMN option_b TEXT DEFAULT '실패'")
    if "created_at" not in existing_columns:
        cur.execute("ALTER TABLE bets ADD COLUMN created_at INTEGER DEFAULT 0")
    if "creator_id" not in existing_columns:
        cur.execute("ALTER TABLE bets ADD COLUMN creator_id INTEGER DEFAULT 0")
    if "duration_seconds" not in existing_columns:
        cur.execute("ALTER TABLE bets ADD COLUMN duration_seconds INTEGER DEFAULT 180")

cur.execute("""CREATE TABLE IF NOT EXISTS wagers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bet_id INTEGER,
    user_id INTEGER,
    choice TEXT,
    amount INTEGER)""")

cur.execute("""CREATE TABLE IF NOT EXISTS temp_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_type TEXT,
    guild_id INTEGER,
    target_user_id INTEGER,
    original_name TEXT,
    original_icon BLOB,
    original_nick TEXT,
    had_nick INTEGER,
    expires_at INTEGER)""")

# temp_changes 테이블 마이그레이션 (닉네임 고정용 컬럼 추가)
cur.execute("PRAGMA table_info(temp_changes)")
temp_columns = [row[1] for row in cur.fetchall()]
if "forced_nick" not in temp_columns:
    cur.execute("ALTER TABLE temp_changes ADD COLUMN forced_nick TEXT")
if "channel_id" not in temp_columns:
    cur.execute("ALTER TABLE temp_changes ADD COLUMN channel_id INTEGER")

# 마인크래프트 연동 (계정 연결 / 후원 주문 기록)
cur.execute("""CREATE TABLE IF NOT EXISTS mc_links (
    mc_uuid TEXT PRIMARY KEY,
    discord_id INTEGER UNIQUE,
    mc_name TEXT,
    linked_at INTEGER)""")
cur.execute("""CREATE TABLE IF NOT EXISTS mc_orders (
    order_id TEXT PRIMARY KEY,
    discord_id INTEGER,
    mc_name TEXT,
    target_name TEXT,
    amount INTEGER,
    status TEXT,
    created_at INTEGER)""")
cur.execute("PRAGMA table_info(mc_orders)")
_mc_cols = [row[1] for row in cur.fetchall()]
if "share" not in _mc_cols:
    cur.execute("ALTER TABLE mc_orders ADD COLUMN share INTEGER DEFAULT 0")
if "share_to" not in _mc_cols:
    cur.execute("ALTER TABLE mc_orders ADD COLUMN share_to TEXT")  # 디스코드 ID 또는 'pending:<마크UUID>'
# 연동 전인 플레이어가 받은 후원 몫 (연동하면 지급)
cur.execute("""CREATE TABLE IF NOT EXISTS mc_pending (
    mc_uuid TEXT PRIMARY KEY,
    amount INTEGER DEFAULT 0)""")
conn.commit()

DURATION_OPTIONS = [
    ("15초", 15),
    ("30초", 30),
    ("1분", 60),
    ("3분", 180),
]

# ---------- 승부예측 설정 ----------
MIN_BET_AMOUNT = 2000          # 첫 배팅 최소 금액
PARTICIPANT_LIST_LIMIT = 15    # 옵션별로 화면에 보여줄 최대 인원

# ---------- 후원 설정 ----------
DONATION_MIN_AMOUNT = 2000     # 최소 후원 금액
DONATION_RECEIVE_RATE = 0.9    # 받는 사람이 실제로 받는 비율 (90%)
DONATION_COOLDOWN = 60         # 후원 후 다음 후원까지 대기 시간(초)
donation_cooldowns = {}        # {user_id: 마지막 후원 시각}

# ---------- 만두집 상점 설정 ----------
TEXT_HIGHLIGHT_COST = 100
SERVER_DECOR_COST = 10000
NICKNAME_CHANGE_COST = 4000
TEMP_CHANGE_DURATION = 86400  # 24시간
SHOP_MENU_TIMEOUT = 120  # 2분

# ---------- 음성 채널 인원수 보너스 설정 ----------
def get_headcount_bonus(headcount):
    if headcount >= 10:
        return 20
    elif headcount >= 6:
        return 15
    elif headcount >= 4:
        return 10
    elif headcount >= 3:
        return 5
    else:
        return 0

def get_points(user_id):
    cur.execute("SELECT points FROM points WHERE user_id=?", (user_id,))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO points (user_id, points) VALUES (?, 0)", (user_id,))
        conn.commit()
        return 0
    return row[0]

def add_points(user_id, amount):
    get_points(user_id)
    cur.execute("UPDATE points SET points = points + ? WHERE user_id=?", (amount, user_id))
    conn.commit()

def get_rank(user_id):
    cur.execute("SELECT user_id FROM points ORDER BY points DESC")
    rows = cur.fetchall()
    for i, (uid,) in enumerate(rows, start=1):
        if uid == user_id:
            return i, len(rows)
    return None, len(rows)

# ---------- 버전 확인 ----------
@bot.command(name="버전확인")
async def 버전확인(ctx):
    await ctx.send(f"🤖 현재 봇 버전: **v{BOT_VERSION}**")

# ---------- 음성 채널 만두 지급 ----------
voice_tracker = {}

@tasks.loop(seconds=60)
async def voice_point_task():
    for guild in bot.guilds:
        for vc in guild.voice_channels:
            human_members = [m for m in vc.members if not m.bot]
            headcount = len(human_members)
            bonus = get_headcount_bonus(headcount)

            for member in human_members:
                uid = member.id
                voice_tracker[uid] = voice_tracker.get(uid, 0) + 60
                elapsed = voice_tracker[uid]

                if elapsed % 600 == 0:
                    add_points(uid, 20 + bonus)
                if elapsed % 3600 == 0:
                    add_points(uid, 10)

@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot:
        return
    if after.channel is None:
        voice_tracker.pop(member.id, None)

# ---------- 만두 확인 / 전체 (슬래시 명령어) ----------
@bot.tree.command(name="만두확인", description="내 만두 개수와 순위를 확인합니다 (나만 볼 수 있음)")
async def 만두확인(interaction: discord.Interaction):
    pts = get_points(interaction.user.id)
    rank, total = get_rank(interaction.user.id)
    msg = f"🥟 {interaction.user.mention}님의 만두: **{pts:,}개**\n순위: **{rank}위** / 총 {total}명"
    await interaction.response.send_message(msg, ephemeral=True)

@bot.tree.command(name="만두전체", description="만두 상위 10명을 확인합니다 (나만 볼 수 있음)")
async def 만두전체(interaction: discord.Interaction):
    cur.execute("SELECT user_id, points FROM points ORDER BY points DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        await interaction.response.send_message("아직 기록된 만두가 없습니다.", ephemeral=True)
        return
    lines = []
    for i, (uid, pts) in enumerate(rows, start=1):
        member = interaction.guild.get_member(uid)
        name = member.display_name if member else f"알 수 없음({uid})"
        lines.append(f"{i}. {name} - {pts:,}개")
    embed = discord.Embed(title="🥟 만두 상위 10위", description="\n".join(lines), color=discord.Color.gold())
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ---------- 만두 지급 (! 명령어, 관리자 전용) ----------
@bot.group(invoke_without_command=True)
async def 만두(ctx):
    await ctx.send("사용법: `!만두 지급 @사용자 개수` (관리자 전용)")

@만두.command(name="지급")
@commands.has_permissions(administrator=True)
async def 만두_지급(ctx, 대상: discord.Member, 개수: int):
    add_points(대상.id, 개수)
    new_total = get_points(대상.id)
    await ctx.send(f"{대상.mention}님에게 만두 **{개수:,}개**를 지급했습니다. (현재 보유: {new_total:,}개) 🥟")

@만두_지급.error
async def 만두_지급_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("이 명령어는 관리자만 사용할 수 있습니다.")
    elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
        await ctx.send("사용법: `!만두 지급 @사용자 개수` (예: `!만두 지급 @홍길동 50`)")

# ---------- 만두 전체후원 (/ 명령어, 관리자 전용) ----------
@bot.tree.command(name="만두전체후원", description="[관리자] 서버의 모든 멤버에게 만두를 지급합니다")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(개수="모든 멤버에게 각각 지급할 만두 수")
async def 만두전체후원(interaction: discord.Interaction, 개수: app_commands.Range[int, 1, 1000000000]):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("이 명령어는 관리자만 사용할 수 있습니다.", ephemeral=True)
        return

    targets = [m for m in interaction.guild.members if not m.bot]
    if not targets:
        await interaction.response.send_message("지급할 멤버가 없습니다.", ephemeral=True)
        return

    for m in targets:
        cur.execute("INSERT OR IGNORE INTO points (user_id, points) VALUES (?, 0)", (m.id,))
        cur.execute("UPDATE points SET points = points + ? WHERE user_id=?", (개수, m.id))
    conn.commit()

    embed = discord.Embed(
        title="🎉 만두 전체후원!",
        description=f"{interaction.user.mention}님이 서버의 모든 멤버에게 만두를 나눠줬습니다!",
        color=discord.Color.gold()
    )
    embed.add_field(name="1인당 지급", value=f"{개수:,}개", inline=True)
    embed.add_field(name="받은 인원", value=f"{len(targets)}명", inline=True)
    embed.add_field(name="총 지급량", value=f"{개수 * len(targets):,}개", inline=True)
    await interaction.response.send_message(embed=embed)

# ================= 만두 후원 =================
@bot.tree.command(name="후원", description=f"멤버에게 메시지와 함께 만두를 후원합니다 (최소 {DONATION_MIN_AMOUNT:,}개)")
@app_commands.guild_only()
@app_commands.describe(
    대상="후원할 멤버",
    개수=f"후원할 만두 수 (최소 {DONATION_MIN_AMOUNT:,}개, 받는 사람은 90%를 받습니다)",
    메시지="함께 보낼 메시지"
)
async def 후원(
    interaction: discord.Interaction,
    대상: discord.Member,
    개수: app_commands.Range[int, DONATION_MIN_AMOUNT, 1000000000],
    메시지: app_commands.Range[str, 1, 200]
):
    sender = interaction.user

    if 대상.bot:
        await interaction.response.send_message("봇에게는 후원할 수 없습니다.", ephemeral=True)
        return
    if 대상.id == sender.id:
        await interaction.response.send_message("자기 자신에게는 후원할 수 없습니다.", ephemeral=True)
        return

    now = time.time()
    remaining = DONATION_COOLDOWN - (now - donation_cooldowns.get(sender.id, 0))
    if remaining > 0:
        await interaction.response.send_message(
            f"연속 후원은 할 수 없습니다. **{int(remaining) + 1}초** 후에 다시 시도해주세요.",
            ephemeral=True
        )
        return

    pts = get_points(sender.id)
    if pts < 개수:
        await interaction.response.send_message(
            f"만두가 부족합니다. (후원하려는 만두: {개수:,}개 / 보유: {pts:,}개)",
            ephemeral=True
        )
        return

    received = int(개수 * DONATION_RECEIVE_RATE)
    add_points(sender.id, -개수)
    add_points(대상.id, received)
    donation_cooldowns[sender.id] = now

    embed = discord.Embed(
        title="🎁 만두 후원 도착!",
        description=f"{sender.mention} 님이 {대상.mention} 님에게 후원했습니다!\n\n💬 **{메시지}**",
        color=discord.Color.orange()
    )
    embed.add_field(name="후원한 만두", value=f"{개수:,}개", inline=True)
    embed.add_field(name="받은 만두 (수수료 10% 제외)", value=f"{received:,}개", inline=True)
    embed.set_thumbnail(url=sender.display_avatar.url)

    await interaction.response.send_message(
        content=대상.mention,
        embed=embed,
        allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[대상])
    )
    await interaction.followup.send(
        f"✅ 후원 완료! 남은 만두: **{pts - 개수:,}개**",
        ephemeral=True
    )

# ================= 만두집 상점 =================

def schedule_temp_change_revert(change_id, expires_at):
    async def revert_task():
        delay = expires_at - int(time.time())
        if delay > 0:
            await discord.utils.sleep_until(discord.utils.utcnow() + datetime.timedelta(seconds=delay))
        await apply_revert(change_id)
    bot.loop.create_task(revert_task())

async def apply_revert(change_id):
    cur.execute("SELECT change_type, guild_id, target_user_id, original_name, original_icon, original_nick, had_nick FROM temp_changes WHERE id=?", (change_id,))
    row = cur.fetchone()
    if not row:
        return
    change_type, guild_id, target_user_id, original_name, original_icon, original_nick, had_nick = row

    # 복구 전에 기록부터 지워야, 원래 닉네임으로 되돌릴 때 닉네임 감시가 다시 막지 않음
    cur.execute("DELETE FROM temp_changes WHERE id=?", (change_id,))
    conn.commit()

    guild = bot.get_guild(guild_id)
    if guild is None:
        return

    try:
        if change_type == "server":
            await guild.edit(name=original_name, icon=original_icon, reason="만두집: 서버 프로필 꾸미기 기간 만료 - 원상복구")
        elif change_type == "nickname":
            member = guild.get_member(target_user_id)
            if member:
                restore_nick = original_nick if had_nick else None
                await member.edit(nick=restore_nick, reason="만두집: 닉네임 교체권 기간 만료 - 원상복구")
    except discord.HTTPException as e:
        print(f"[만두집 복구 실패] change_id={change_id}, error={e}")

def get_active_nick_lock(guild_id, user_id):
    cur.execute(
        "SELECT id, forced_nick, channel_id FROM temp_changes "
        "WHERE change_type='nickname' AND guild_id=? AND target_user_id=? AND expires_at>? "
        "ORDER BY id DESC LIMIT 1",
        (guild_id, user_id, int(time.time()))
    )
    return cur.fetchone()

def restore_pending_temp_changes():
    cur.execute("SELECT id, expires_at FROM temp_changes")
    rows = cur.fetchall()
    now = int(time.time())
    for change_id, expires_at in rows:
        if expires_at <= now:
            bot.loop.create_task(apply_revert(change_id))
        else:
            schedule_temp_change_revert(change_id, expires_at)

# ---------- /만두집 메인 메뉴 ----------
class ShopMainView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=SHOP_MENU_TIMEOUT)
        self.message = None

    async def close_menu(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
        self.stop()

    async def on_timeout(self):
        await self.close_menu()

    @discord.ui.button(label=f"✨ 텍스트 강조 ({TEXT_HIGHLIGHT_COST}개)", style=discord.ButtonStyle.blurple)
    async def highlight_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pts = get_points(interaction.user.id)
        if pts < TEXT_HIGHLIGHT_COST:
            await interaction.response.send_message(f"만두가 부족합니다. (필요: {TEXT_HIGHLIGHT_COST}개 / 보유: {pts:,}개)", ephemeral=True)
            return
        await interaction.response.send_modal(HighlightModal())
        await self.close_menu()

    @discord.ui.button(label=f"🖼️ 서버 프로필 꾸미기 ({SERVER_DECOR_COST}개)", style=discord.ButtonStyle.blurple)
    async def server_decor_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pts = get_points(interaction.user.id)
        if pts < SERVER_DECOR_COST:
            await interaction.response.send_message(f"만두가 부족합니다. (필요: {SERVER_DECOR_COST:,}개 / 보유: {pts:,}개)", ephemeral=True)
            return
        if not interaction.guild.me.guild_permissions.manage_guild:
            await interaction.response.send_message("⚠️ 봇에게 '서버 관리' 권한이 없어서 사용할 수 없습니다. 관리자에게 문의해주세요.", ephemeral=True)
            return
        await interaction.response.send_modal(ServerDecorModal())
        await self.close_menu()

    @discord.ui.button(label=f"🏷️ 타인 닉네임 1일 교체권 ({NICKNAME_CHANGE_COST}개)", style=discord.ButtonStyle.blurple)
    async def nickname_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        pts = get_points(interaction.user.id)
        if pts < NICKNAME_CHANGE_COST:
            await interaction.response.send_message(f"만두가 부족합니다. (필요: {NICKNAME_CHANGE_COST:,}개 / 보유: {pts:,}개)", ephemeral=True)
            return
        if not interaction.guild.me.guild_permissions.manage_nicknames:
            await interaction.response.send_message("⚠️ 봇에게 '닉네임 관리' 권한이 없어서 사용할 수 없습니다. 관리자에게 문의해주세요.", ephemeral=True)
            return
        await interaction.response.send_message(
            "닉네임을 바꿀 대상을 아래 목록에서 선택해주세요:",
            view=NicknameTargetSelectView(),
            ephemeral=True
        )
        await self.close_menu()

@bot.tree.command(name="만두집", description="만두로 할 수 있는 것들을 확인합니다 (나만 볼 수 있음)")
async def 만두집(interaction: discord.Interaction):
    pts = get_points(interaction.user.id)
    embed = discord.Embed(
        title="🥟 만두집 상점",
        description=f"현재 보유 만두: **{pts:,}개**\n\n아래 버튼을 눌러 만두를 사용해보세요! (2분간 미사용 시 자동 종료)",
        color=discord.Color.orange()
    )
    embed.add_field(name="✨ 텍스트 강조", value=f"{TEXT_HIGHLIGHT_COST}개 · 원하는 문구를 화려하게 강조해서 채팅에 게시", inline=False)
    embed.add_field(name="🖼️ 서버 프로필 꾸미기", value=f"{SERVER_DECOR_COST:,}개 · 24시간 동안 서버 이름/아이콘 변경 (이후 자동 복구)", inline=False)
    embed.add_field(name="🏷️ 타인 닉네임 1일 교체권", value=f"{NICKNAME_CHANGE_COST:,}개 · 상대 닉네임을 24시간 동안 변경 (이후 자동 복구)", inline=False)

    view = ShopMainView()
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    view.message = await interaction.original_response()

# ---------- 1. 텍스트 강조 ----------
class HighlightModal(discord.ui.Modal, title="✨ 텍스트 강조"):
    text_input = discord.ui.TextInput(
        label="강조하고 싶은 문구를 입력하세요",
        placeholder="예: 오늘 방송 대박!",
        max_length=100,
        style=discord.TextStyle.paragraph
    )

    async def on_submit(self, interaction: discord.Interaction):
        pts = get_points(interaction.user.id)
        if pts < TEXT_HIGHLIGHT_COST:
            await interaction.response.send_message(f"만두가 부족합니다. (필요: {TEXT_HIGHLIGHT_COST}개 / 보유: {pts:,}개)", ephemeral=True)
            return

        add_points(interaction.user.id, -TEXT_HIGHLIGHT_COST)

        text = self.text_input.value
        embed = discord.Embed(
            description=f"# 🌟 {text} 🌟",
            color=discord.Color.gold()
        )
        embed.set_author(name=f"{interaction.user.display_name}님의 강조 메시지", icon_url=interaction.user.display_avatar.url)
        embed.set_footer(text="✨ 만두 " + str(TEXT_HIGHLIGHT_COST) + "개로 강조된 메시지입니다 ✨")

        await interaction.response.send_message("강조 메시지를 게시했습니다! 🎉", ephemeral=True)
        await interaction.channel.send(content="🎉🎊✨━━━━━━━━━━━━━━━━━━━✨🎊🎉", embed=embed)

# ---------- 2. 서버 프로필 꾸미기 ----------
class ServerDecorModal(discord.ui.Modal, title="🖼️ 서버 프로필 꾸미기"):
    new_name = discord.ui.TextInput(
        label="새 서버 이름",
        placeholder="예: 오늘은 만두데이",
        max_length=100
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "좋습니다! 이제 **이 채널에 아이콘으로 쓸 이미지 파일을 첨부**해서 아무 메시지나 보내주세요. (2분 이내, 이미지 하나만)",
            ephemeral=True
        )

        def check(m):
            return m.author.id == interaction.user.id and m.channel.id == interaction.channel_id and len(m.attachments) > 0

        try:
            msg = await bot.wait_for("message", check=check, timeout=120)
        except Exception:
            await interaction.followup.send("⏰ 시간이 초과되어 취소되었습니다. 만두는 차감되지 않았습니다.", ephemeral=True)
            return

        attachment = msg.attachments[0]
        if not attachment.content_type or "image" not in attachment.content_type:
            await interaction.followup.send("이미지 파일이 아닙니다. 처음부터 다시 시도해주세요. 만두는 차감되지 않았습니다.", ephemeral=True)
            return

        pts = get_points(interaction.user.id)
        if pts < SERVER_DECOR_COST:
            await interaction.followup.send(f"만두가 부족합니다. (필요: {SERVER_DECOR_COST:,}개 / 보유: {pts:,}개)", ephemeral=True)
            return

        guild = interaction.guild
        try:
            original_icon_bytes = await guild.icon.read() if guild.icon else None
        except Exception:
            original_icon_bytes = None
        original_name = guild.name

        new_icon_bytes = await attachment.read()

        try:
            await guild.edit(name=self.new_name.value, icon=new_icon_bytes, reason=f"{interaction.user}님이 만두집 - 서버 프로필 꾸미기 사용")
        except discord.HTTPException as e:
            await interaction.followup.send(f"⚠️ 서버 프로필 변경에 실패했습니다: {e}", ephemeral=True)
            return

        add_points(interaction.user.id, -SERVER_DECOR_COST)
        expires_at = int(time.time()) + TEMP_CHANGE_DURATION

        cur.execute(
            "INSERT INTO temp_changes (change_type, guild_id, target_user_id, original_name, original_icon, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("server", guild.id, None, original_name, original_icon_bytes, expires_at)
        )
        conn.commit()
        change_id = cur.lastrowid
        schedule_temp_change_revert(change_id, expires_at)

        try:
            await msg.delete()
        except discord.HTTPException:
            pass

        await interaction.followup.send(
            "✅ 서버 프로필이 변경되었습니다! 24시간 후 자동으로 원래대로 복구됩니다.",
            ephemeral=True
        )
        await interaction.channel.send(f"🖼️ {interaction.user.mention}님이 만두 {SERVER_DECOR_COST:,}개로 서버 프로필을 하루 동안 꾸몄습니다!")

# ---------- 3. 타인 닉네임 1일 교체권 (유저 선택 드롭다운 방식) ----------
class NicknameTargetSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=SHOP_MENU_TIMEOUT)
        self.message = None

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="닉네임을 바꿀 대상을 선택하세요", min_values=1, max_values=1)
    async def select_target(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        target = select.values[0]

        if target.bot:
            await interaction.response.send_message("봇의 닉네임은 변경할 수 없습니다.", ephemeral=True)
            return

        if target.id == interaction.guild.owner_id:
            await interaction.response.send_message("서버 소유자의 닉네임은 변경할 수 없습니다.", ephemeral=True)
            return

        member = interaction.guild.get_member(target.id)
        if member is None:
            await interaction.response.send_message("해당 사용자를 서버에서 찾을 수 없습니다.", ephemeral=True)
            return

        if member.top_role >= interaction.guild.me.top_role:
            await interaction.response.send_message("봇보다 역할이 높거나 같은 사용자의 닉네임은 변경할 수 없습니다.", ephemeral=True)
            return

        if get_active_nick_lock(interaction.guild.id, member.id):
            await interaction.response.send_message("이 사용자는 이미 닉네임 교체권이 적용 중입니다. 기간이 끝난 뒤 다시 시도해주세요.", ephemeral=True)
            return

        await interaction.response.send_modal(NicknameChangeModal(member))

        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass
        self.stop()

class NicknameChangeModal(discord.ui.Modal, title="🏷️ 새 닉네임 입력"):
    new_nick_input = discord.ui.TextInput(
        label="바꿀 닉네임",
        placeholder="예: 오늘의 주인공",
        max_length=32
    )

    def __init__(self, target_member: discord.Member):
        super().__init__()
        self.target_member = target_member

    async def on_submit(self, interaction: discord.Interaction):
        pts = get_points(interaction.user.id)
        if pts < NICKNAME_CHANGE_COST:
            await interaction.response.send_message(f"만두가 부족합니다. (필요: {NICKNAME_CHANGE_COST:,}개 / 보유: {pts:,}개)", ephemeral=True)
            return

        target = self.target_member
        if get_active_nick_lock(interaction.guild.id, target.id):
            await interaction.response.send_message("이 사용자는 이미 닉네임 교체권이 적용 중입니다. 만두는 차감되지 않았습니다.", ephemeral=True)
            return

        original_nick = target.nick
        had_nick = 1 if original_nick is not None else 0
        forced_nick = self.new_nick_input.value

        try:
            await target.edit(nick=forced_nick, reason=f"{interaction.user}님이 만두집 - 닉네임 교체권 사용")
        except discord.HTTPException as e:
            await interaction.response.send_message(f"⚠️ 닉네임 변경에 실패했습니다: {e}", ephemeral=True)
            return

        add_points(interaction.user.id, -NICKNAME_CHANGE_COST)
        expires_at = int(time.time()) + TEMP_CHANGE_DURATION

        cur.execute(
            "INSERT INTO temp_changes (change_type, guild_id, target_user_id, original_nick, had_nick, expires_at, forced_nick, channel_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("nickname", interaction.guild.id, target.id, original_nick, had_nick, expires_at, forced_nick, interaction.channel_id)
        )
        conn.commit()
        change_id = cur.lastrowid
        schedule_temp_change_revert(change_id, expires_at)

        await interaction.response.send_message(
            f"✅ {target.mention}님의 닉네임을 **'{self.new_nick_input.value}'**(으)로 변경했습니다! 24시간 후 자동으로 원래대로 복구됩니다.",
            ephemeral=True
        )
        await interaction.channel.send(f"🏷️ {interaction.user.mention}님이 만두 {NICKNAME_CHANGE_COST:,}개로 {target.mention}님의 닉네임을 하루 동안 바꿨습니다!")

# ---------- 닉네임 교체권 감시 (당사자가 바꾸면 즉시 되돌림) ----------
@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.nick == after.nick or after.bot:
        return

    lock = get_active_nick_lock(after.guild.id, after.id)
    if not lock:
        return
    _, forced_nick, channel_id = lock
    if not forced_nick or after.nick == forced_nick:
        return

    try:
        await after.edit(nick=forced_nick, reason="만두집: 닉네임 교체권 적용 중 - 변경 차단")
    except discord.HTTPException as e:
        print(f"[닉네임 고정 실패] user={after.id}, error={e}")
        return

    channel = bot.get_channel(channel_id) if channel_id else None
    if channel:
        try:
            await channel.send(f"🚫 {after.mention}님, 닉네임 교체권이 적용 중이라 닉네임을 바꿀 수 없어요! **'{forced_nick}'**(으)로 되돌렸습니다.")
        except discord.HTTPException:
            pass

@bot.event
async def on_member_join(member: discord.Member):
    if member.bot:
        return
    lock = get_active_nick_lock(member.guild.id, member.id)
    if lock and lock[1]:
        try:
            await member.edit(nick=lock[1], reason="만두집: 닉네임 교체권 적용 중 - 재입장 시 재적용")
        except discord.HTTPException:
            pass

# ================= 승부예측 시스템 =================
def get_bet_participants(bet_id, guild):
    cur.execute("SELECT user_id, choice, amount FROM wagers WHERE bet_id=? ORDER BY amount DESC", (bet_id,))
    result = {"a": [], "b": []}
    for uid, choice, amount in cur.fetchall():
        member = guild.get_member(uid) if guild else None
        name = member.display_name if member else "알 수 없음"
        if choice in result:
            result[choice].append((name, amount))
    return result

def format_participants(entries):
    if not entries:
        return "아직 참여자가 없습니다"
    lines = [f"• {name} — {amount:,}개" for name, amount in entries[:PARTICIPANT_LIST_LIMIT]]
    if len(entries) > PARTICIPANT_LIST_LIMIT:
        lines.append(f"…외 {len(entries) - PARTICIPANT_LIST_LIMIT}명")
    return "\n".join(lines)[:1024]

def build_bet_embed(title, option_a, option_b, participants, status, created_at, duration_seconds):
    a_list = participants["a"]
    b_list = participants["b"]
    a_total = sum(amount for _, amount in a_list)
    b_total = sum(amount for _, amount in b_list)

    embed = discord.Embed(
        title=f"🔮 승부예측: {title}",
        description=f"최소 배팅: **{MIN_BET_AMOUNT:,}개** · 한쪽에 배팅하면 반대쪽은 불가 (같은 쪽 추가 배팅 가능)",
        color=discord.Color.blurple()
    )
    embed.add_field(
        name=f"✅ {option_a} — {len(a_list)}명 / {a_total:,}개",
        value=format_participants(a_list),
        inline=True
    )
    embed.add_field(
        name=f"❌ {option_b} — {len(b_list)}명 / {b_total:,}개",
        value=format_participants(b_list),
        inline=True
    )
    if status == "open":
        remaining = duration_seconds - (int(time.time()) - created_at)
        if remaining > 0:
            embed.set_footer(text=f"상태: 진행중 (배팅 마감까지 약 {remaining // 60}분 {remaining % 60}초)")
        else:
            embed.set_footer(text="상태: 배팅 마감됨 · 결과 발표 대기중")
    elif status == "cancelled":
        embed.set_footer(text="상태: 취소됨 (전액 환불)")
    else:
        winner_name = option_a if status == "a" else option_b
        embed.set_footer(text=f"상태: 종료 (승리: {winner_name})")
    return embed

async def refresh_bet_message(bet_id, view=None):
    cur.execute("SELECT title, option_a, option_b, status, channel_id, message_id, created_at, duration_seconds FROM bets WHERE bet_id=?", (bet_id,))
    row = cur.fetchone()
    if not row:
        return
    title, option_a, option_b, status, channel_id, message_id, created_at, duration_seconds = row

    channel = bot.get_channel(channel_id)
    if channel is None or not message_id:
        return
    participants = get_bet_participants(bet_id, getattr(channel, "guild", None))
    embed = build_bet_embed(title, option_a, option_b, participants, status, created_at, duration_seconds)

    try:
        msg = await channel.fetch_message(message_id)
        await msg.edit(embed=embed, view=view)
    except discord.NotFound:
        pass

class BetModal(discord.ui.Modal):
    def __init__(self, bet_id, choice, option_a_label, option_b_label, current_points, extra_mode=False):
        label = option_a_label if choice == "a" else option_b_label
        title_text = f"'{label}'에 추가 배팅하기" if extra_mode else f"'{label}'에 배팅하기"
        super().__init__(title=title_text[:45])
        self.bet_id = bet_id
        self.choice = choice
        self.option_a_label = option_a_label
        self.option_b_label = option_b_label
        if extra_mode:
            input_label = f"추가 배팅할 만두 수 (보유 {current_points:,}개)"
            placeholder = f"현재 보유: {current_points:,}개 · 숫자만 입력"
        else:
            input_label = f"배팅할 만두 수 (최소 {MIN_BET_AMOUNT:,} · 보유 {current_points:,})"
            placeholder = f"최소 {MIN_BET_AMOUNT:,}개 · 숫자만 입력"
        self.amount_input = discord.ui.TextInput(
            label=input_label[:45],
            placeholder=placeholder,
            max_length=10
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        cur.execute("SELECT status, created_at, duration_seconds FROM bets WHERE bet_id=?", (self.bet_id,))
        row = cur.fetchone()
        if not row or row[0] != "open":
            await interaction.response.send_message("이 승부예측은 더 이상 참여할 수 없습니다.", ephemeral=True)
            return
        status, created_at, duration_seconds = row
        if int(time.time()) - created_at > duration_seconds:
            await interaction.response.send_message("배팅 가능 시간이 지났습니다.", ephemeral=True)
            return

        try:
            amount = int(self.amount_input.value.replace(",", ""))
        except ValueError:
            await interaction.response.send_message("숫자만 입력해주세요.", ephemeral=True)
            return
        if amount <= 0:
            await interaction.response.send_message("1 이상의 값을 입력해주세요.", ephemeral=True)
            return

        user_points = get_points(interaction.user.id)
        if amount > user_points:
            await interaction.response.send_message(f"만두가 부족합니다. (보유: {user_points:,}개)", ephemeral=True)
            return

        cur.execute("SELECT choice, amount FROM wagers WHERE bet_id=? AND user_id=?", (self.bet_id, interaction.user.id))
        existing = cur.fetchone()

        if existing:
            existing_choice, existing_amount = existing
            if existing_choice != self.choice:
                existing_label = self.option_a_label if existing_choice == "a" else self.option_b_label
                await interaction.response.send_message(
                    f"이미 **'{existing_label}'**에 배팅하셨습니다. 반대쪽에는 배팅할 수 없습니다. (같은 쪽에는 추가 배팅 가능)",
                    ephemeral=True
                )
                return
            add_points(interaction.user.id, -amount)
            cur.execute("UPDATE wagers SET amount = amount + ? WHERE bet_id=? AND user_id=?", (amount, self.bet_id, interaction.user.id))
            conn.commit()
            new_total = existing_amount + amount
            await interaction.response.send_message(f"만두 {amount:,}개를 추가로 배팅했습니다! (이 승부예측 총 배팅: {new_total:,}개)", ephemeral=True)
        else:
            if amount < MIN_BET_AMOUNT:
                await interaction.response.send_message(f"첫 배팅은 최소 **{MIN_BET_AMOUNT:,}개**부터 가능합니다.", ephemeral=True)
                return
            add_points(interaction.user.id, -amount)
            cur.execute("INSERT INTO wagers (bet_id, user_id, choice, amount) VALUES (?, ?, ?, ?)",
                        (self.bet_id, interaction.user.id, self.choice, amount))
            conn.commit()
            await interaction.response.send_message(f"만두 {amount:,}개를 배팅했습니다!", ephemeral=True)

        await refresh_bet_message(self.bet_id, view=BetView(self.bet_id, self.option_a_label, self.option_b_label))

class BetView(discord.ui.View):
    def __init__(self, bet_id, option_a, option_b):
        super().__init__(timeout=None)
        self.bet_id = bet_id

        btn_a = discord.ui.Button(label=option_a[:80], style=discord.ButtonStyle.green, custom_id=f"pred_a_{bet_id}")
        btn_b = discord.ui.Button(label=option_b[:80], style=discord.ButtonStyle.red, custom_id=f"pred_b_{bet_id}")

        async def open_modal(interaction: discord.Interaction, choice: str):
            current_points = get_points(interaction.user.id)
            cur.execute("SELECT choice FROM wagers WHERE bet_id=? AND user_id=?", (bet_id, interaction.user.id))
            existing = cur.fetchone()
            other = "b" if choice == "a" else "a"
            other_label = option_b if other == "b" else option_a

            if existing and existing[0] == other:
                await interaction.response.send_message(f"이미 **'{other_label}'**에 배팅하셨습니다. 반대쪽에는 배팅할 수 없습니다.", ephemeral=True)
                return
            if not existing and current_points < MIN_BET_AMOUNT:
                await interaction.response.send_message(
                    f"배팅은 최소 **{MIN_BET_AMOUNT:,}개**부터 가능합니다. (보유: {current_points:,}개)",
                    ephemeral=True
                )
                return

            extra_mode = bool(existing and existing[0] == choice)
            modal = BetModal(bet_id, choice, option_a, option_b, current_points, extra_mode=extra_mode)
            await interaction.response.send_modal(modal)

        async def on_a(interaction: discord.Interaction):
            await open_modal(interaction, "a")

        async def on_b(interaction: discord.Interaction):
            await open_modal(interaction, "b")

        btn_a.callback = on_a
        btn_b.callback = on_b
        self.add_item(btn_a)
        self.add_item(btn_b)

async def close_betting_after_delay(bet_id, duration_seconds):
    await discord.utils.sleep_until(discord.utils.utcnow() + datetime.timedelta(seconds=duration_seconds))
    cur.execute("SELECT status FROM bets WHERE bet_id=?", (bet_id,))
    row = cur.fetchone()
    if row and row[0] == "open":
        await refresh_bet_message(bet_id, view=None)

class DurationSelectView(discord.ui.View):
    def __init__(self, creator_id, title, option_a, option_b):
        super().__init__(timeout=60)
        self.creator_id = creator_id
        self.title_text = title
        self.option_a = option_a
        self.option_b = option_b

        for label, seconds in DURATION_OPTIONS:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.blurple)

            async def callback(interaction: discord.Interaction, seconds=seconds, label=label):
                if interaction.user.id != self.creator_id:
                    await interaction.response.send_message("이 승부예측을 만든 본인만 제한시간을 선택할 수 있습니다.", ephemeral=True)
                    return

                cur.execute("SELECT bet_id FROM bets WHERE status='open'")
                if cur.fetchone():
                    await interaction.response.edit_message(
                        content="이미 다른 승부예측이 먼저 시작되었습니다. 이 예측은 생성되지 않습니다.",
                        view=None
                    )
                    self.stop()
                    return

                channel = interaction.channel
                created_at = int(time.time())
                cur.execute(
                    "INSERT INTO bets (title, option_a, option_b, status, channel_id, created_at, creator_id, duration_seconds) VALUES (?, ?, ?, 'open', ?, ?, ?, ?)",
                    (self.title_text, self.option_a, self.option_b, channel.id, created_at, self.creator_id, seconds)
                )
                conn.commit()
                bet_id = cur.lastrowid

                empty = {"a": [], "b": []}
                embed = build_bet_embed(self.title_text, self.option_a, self.option_b, empty, "open", created_at, seconds)
                bet_view = BetView(bet_id, self.option_a, self.option_b)

                await interaction.response.edit_message(
                    content=f"✅ 제한시간 **{label}**으로 승부예측이 생성되었습니다!",
                    view=None
                )
                msg = await channel.send(embed=embed, view=bet_view)
                cur.execute("UPDATE bets SET message_id=? WHERE bet_id=?", (msg.id, bet_id))
                conn.commit()

                bot.loop.create_task(close_betting_after_delay(bet_id, seconds))
                self.stop()

            btn.callback = callback
            self.add_item(btn)

# ---------- 승부예측 생성 (/ 슬래시 명령어) ----------
승부예측_slash = app_commands.Group(name="승부예측", description="승부예측 관련 명령어")

@승부예측_slash.command(name="생성", description="새로운 승부예측을 만듭니다 (제한시간은 다음 단계에서 선택)")
@app_commands.describe(제목="승부예측 제목", 성공옵션="첫 번째 선택지 이름 (예: 성공)", 실패옵션="두 번째 선택지 이름 (예: 실패)")
async def 승부예측_생성(
    interaction: discord.Interaction,
    제목: app_commands.Range[str, 1, 100],
    성공옵션: app_commands.Range[str, 1, 80],
    실패옵션: app_commands.Range[str, 1, 80]
):
    try:
        cur.execute("SELECT bet_id, title FROM bets WHERE status='open'")
        existing = cur.fetchone()
        if existing:
            await interaction.response.send_message(
                f"이미 진행 중인 승부예측이 있습니다 (제목: {existing[1]}). 먼저 종료해주세요.",
                ephemeral=True
            )
            return

        if 성공옵션 == 실패옵션:
            await interaction.response.send_message("두 선택지의 이름은 서로 달라야 합니다.", ephemeral=True)
            return

        view = DurationSelectView(interaction.user.id, 제목, 성공옵션, 실패옵션)
        await interaction.response.send_message(
            f"🔮 **{제목}** ('{성공옵션}' vs '{실패옵션}')\n배팅 제한시간을 선택해주세요:",
            view=view,
            ephemeral=True
        )
    except Exception as e:
        error_text = traceback.format_exc()
        print(f"[승부예측 생성 오류]\n{error_text}")
        if not interaction.response.is_done():
            await interaction.response.send_message(f"⚠️ 승부예측 생성 중 오류가 발생했습니다:\n```{str(e)}```", ephemeral=True)

bot.tree.add_command(승부예측_slash)

# ---------- 승부예측 종료 / 전체종료 / 상태 (! 명령어) ----------
@bot.group(invoke_without_command=True)
async def 승부예측(ctx):
    await ctx.send(
        '사용법:\n'
        '`/승부예측 생성` (제목·선택지 입력 후 제한시간 선택)\n'
        '`!승부예측 종료 결과` (생성한 본인만 가능)\n'
        '`!승부예측 전체종료` (관리자 전용, 누가 만들었든 취소 가능)\n'
        '`!승부예측 상태` (현재 상태 확인)'
    )

@승부예측.command(name="생성")
async def 승부예측_생성_안내(ctx, *, _=None):
    await ctx.send("승부예측 생성은 이제 `/승부예측 생성`으로 해주세요! 🔮")

@승부예측.command(name="상태")
async def 승부예측_상태(ctx):
    cur.execute("SELECT bet_id, title, option_a, option_b, status, created_at, creator_id, duration_seconds FROM bets ORDER BY bet_id DESC LIMIT 1")
    row = cur.fetchone()
    if not row:
        await ctx.send("아직 생성된 승부예측 기록이 전혀 없습니다.")
        return
    bet_id, title, option_a, option_b, status, created_at, creator_id, duration_seconds = row
    creator = ctx.guild.get_member(creator_id)
    creator_name = creator.display_name if creator else str(creator_id)
    await ctx.send(
        f"가장 최근 승부예측 정보:\n"
        f"- ID: {bet_id}\n"
        f"- 제목: {title}\n"
        f"- 옵션: {option_a} / {option_b}\n"
        f"- 상태: {status}\n"
        f"- 생성자: {creator_name}\n"
        f"- 제한시간: {duration_seconds}초\n"
        f"- 생성 시각(유닉스): {created_at}"
    )

@승부예측.command(name="종료")
async def 승부예측_종료(ctx, *, 결과: str):
    cur.execute("SELECT bet_id, title, option_a, option_b, creator_id FROM bets WHERE status='open'")
    row = cur.fetchone()
    if not row:
        await ctx.send("진행 중인 승부예측이 없습니다.")
        return
    bet_id, title, option_a, option_b, creator_id = row

    if ctx.author.id != creator_id:
        creator = ctx.guild.get_member(creator_id)
        creator_name = creator.display_name if creator else "알 수 없음"
        await ctx.send(f"이 승부예측은 **{creator_name}**님이 생성한 것이라 본인만 종료할 수 있습니다. (관리자는 `!승부예측 전체종료`로 취소 가능)")
        return

    if 결과 == option_a:
        win_choice, lose_choice, win_status = "a", "b", "a"
    elif 결과 == option_b:
        win_choice, lose_choice, win_status = "b", "a", "b"
    else:
        await ctx.send(f"'{option_a}' 또는 '{option_b}' 중에서 정확히 입력해주세요.")
        return

    cur.execute("SELECT user_id, amount FROM wagers WHERE bet_id=? AND choice=?", (bet_id, win_choice))
    winners = cur.fetchall()
    cur.execute("SELECT user_id, amount FROM wagers WHERE bet_id=? AND choice=?", (bet_id, lose_choice))
    losers = cur.fetchall()

    total_win_pool = sum(a for _, a in winners)
    total_lose_pool = sum(a for _, a in losers)

    result_lines = []
    if total_win_pool == 0:
        for uid, amt in losers:
            add_points(uid, amt)
        result_lines.append("승리 측 참여자가 없어 배팅 만두가 전액 반환되었습니다.")
    else:
        for uid, amt in winners:
            share = int(total_lose_pool * (amt / total_win_pool))
            payout = amt + share
            add_points(uid, payout)
            member = ctx.guild.get_member(uid)
            name = member.display_name if member else str(uid)
            result_lines.append(f"{name}: +{payout:,}개 (원금 {amt:,} + 배당 {share:,})")

    cur.execute("UPDATE bets SET status=? WHERE bet_id=?", (win_status, bet_id))
    conn.commit()
    await refresh_bet_message(bet_id, view=None)

    result_embed = discord.Embed(title=f"🎉 승부예측 종료: {title}", description=f"결과: **{결과}**", color=discord.Color.green())
    result_embed.add_field(name="배당 내역", value=("\n".join(result_lines) if result_lines else "없음")[:1024], inline=False)
    await ctx.send(embed=result_embed)

@승부예측.command(name="전체종료")
@commands.has_permissions(administrator=True)
async def 승부예측_전체종료(ctx):
    cur.execute("SELECT bet_id, title FROM bets WHERE status='open'")
    row = cur.fetchone()
    if not row:
        await ctx.send("진행 중인 승부예측이 없습니다.")
        return
    bet_id, title = row

    cur.execute("SELECT user_id, amount FROM wagers WHERE bet_id=?", (bet_id,))
    all_wagers = cur.fetchall()
    for uid, amt in all_wagers:
        add_points(uid, amt)

    cur.execute("UPDATE bets SET status='cancelled' WHERE bet_id=?", (bet_id,))
    conn.commit()
    await refresh_bet_message(bet_id, view=None)

    await ctx.send(f"승부예측 '{title}'이(가) 취소되었습니다. 배팅했던 만두는 전액 환불되었습니다.")

@승부예측_전체종료.error
async def 승부예측_전체종료_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("이 명령어는 관리자만 사용할 수 있습니다.")

# ================= 마인크래프트 연동 =================
# 마크 서버(MandooLink 플러그인)가 비공개 채널에 웹후크 메시지로 요청을 올리면,
# 봇이 처리한 뒤 그 메시지를 수정해서 결과를 남깁니다.
MC_LINK_CODE_SECONDS = 300
MC_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 헷갈리는 I, O, 0, 1 제외
mc_link_codes = {}      # {코드: (디스코드 유저 ID, 만료 시각)}
mc_session = None
MC_SHARE_RATE = 75   # 마크 후원 시 받는 사람이 디스코드 만두로 받는 비율(%) — 수수료 25%

_mc_match = re.search(r"/webhooks/(\d+)/[\w-]+$", MC_WEBHOOK_URL)
MC_WEBHOOK_ID = int(_mc_match.group(1)) if _mc_match else None

@bot.tree.command(name="마크연동", description="마인크래프트 계정과 만두를 연동할 코드를 받습니다 (나만 볼 수 있음)")
async def 마크연동(interaction: discord.Interaction):
    if MC_WEBHOOK_ID is None:
        await interaction.response.send_message("아직 마인크래프트 연동이 설정되지 않았습니다. 관리자에게 문의해주세요.", ephemeral=True)
        return
    now = time.time()
    for old, (uid, expires_at) in list(mc_link_codes.items()):
        if uid == interaction.user.id or expires_at < now:
            del mc_link_codes[old]
    code = "".join(secrets.choice(MC_CODE_CHARS) for _ in range(6))
    mc_link_codes[code] = (interaction.user.id, now + MC_LINK_CODE_SECONDS)

    cur.execute("SELECT mc_name FROM mc_links WHERE discord_id=?", (interaction.user.id,))
    row = cur.fetchone()
    current = f"\n현재 연동된 계정: **{row[0]}** (새로 연동하면 바뀝니다)" if row else ""
    await interaction.response.send_message(
        f"⛏️ 마인크래프트 서버에서 5분 안에 아래 명령어를 입력해주세요.\n```/만두연동 {code}```"
        f"⚠️ 이 코드를 쓴 사람이 내 만두를 사용할 수 있으니 **다른 사람에게 알려주지 마세요.**{current}",
        ephemeral=True
    )

@bot.tree.command(name="마크연동해제", description="연동된 마인크래프트 계정을 해제합니다 (나만 볼 수 있음)")
async def 마크연동해제(interaction: discord.Interaction):
    cur.execute("DELETE FROM mc_links WHERE discord_id=?", (interaction.user.id,))
    removed = cur.rowcount
    conn.commit()
    msg = "✅ 마인크래프트 연동을 해제했습니다." if removed else "연동된 마인크래프트 계정이 없습니다."
    await interaction.response.send_message(msg, ephemeral=True)

def mc_handle_link(req):
    entry = mc_link_codes.pop(str(req["code"]), None)
    if entry is None or entry[1] < time.time():
        return {"r": "bad_code"}
    discord_id = entry[0]
    cur.execute("DELETE FROM mc_links WHERE mc_uuid=? OR discord_id=?", (req["uuid"], discord_id))
    cur.execute("INSERT INTO mc_links (mc_uuid, discord_id, mc_name, linked_at) VALUES (?, ?, ?, ?)",
                (req["uuid"], discord_id, req["name"], int(time.time())))
    # 연동 전에 받아 둔 후원 몫 지급
    cur.execute("SELECT amount FROM mc_pending WHERE mc_uuid=?", (req["uuid"],))
    row = cur.fetchone()
    pending = row[0] if row else 0
    get_points(discord_id)
    if pending > 0:
        cur.execute("UPDATE points SET points = points + ? WHERE user_id=?", (pending, discord_id))
        cur.execute("UPDATE mc_orders SET share_to=? WHERE share_to=?", (str(discord_id), "pending:" + req["uuid"]))
    cur.execute("DELETE FROM mc_pending WHERE mc_uuid=?", (req["uuid"],))
    conn.commit()
    return {"r": "ok", "bal": get_points(discord_id), "pending": pending}

def mc_handle_donate(req):
    order_id, amount = req["id"], req["amount"]
    if type(amount) is not int or amount <= 0:
        return {"r": "error"}

    cur.execute("SELECT discord_id FROM mc_links WHERE mc_uuid=?", (req["uuid"],))
    link = cur.fetchone()

    # 같은 주문이 다시 오면 절대 두 번 차감하지 않음 (취소가 먼저 도착한 주문도 거절)
    cur.execute("SELECT status FROM mc_orders WHERE order_id=?", (order_id,))
    if cur.fetchone():
        return {"r": "duplicate"}
    if link is None:
        return {"r": "no_link"}

    discord_id = link[0]
    balance = get_points(discord_id)
    if balance < amount:
        return {"r": "no_money", "bal": balance}

    # 받는 사람 몫 (자기 자신에게 후원하면 없음)
    share, share_to, linked = 0, None, False
    target_uuid = req.get("target_uuid")
    if target_uuid and target_uuid != req["uuid"]:
        cur.execute("SELECT discord_id FROM mc_links WHERE mc_uuid=?", (target_uuid,))
        trow = cur.fetchone()
        if trow is None or trow[0] != discord_id:
            share = amount * MC_SHARE_RATE // 100
            if trow:
                share_to, linked = str(trow[0]), True
                get_points(trow[0])
            else:
                share_to = "pending:" + target_uuid

    # 차감, 받는 사람 몫, 주문 기록을 한 번에 저장
    cur.execute("UPDATE points SET points = points - ? WHERE user_id=?", (amount, discord_id))
    if share and linked:
        cur.execute("UPDATE points SET points = points + ? WHERE user_id=?", (share, int(share_to)))
    elif share:
        cur.execute("INSERT INTO mc_pending (mc_uuid, amount) VALUES (?, ?) "
                    "ON CONFLICT(mc_uuid) DO UPDATE SET amount = amount + excluded.amount", (target_uuid, share))
    cur.execute("INSERT INTO mc_orders (order_id, discord_id, mc_name, target_name, amount, status, created_at, share, share_to) "
                "VALUES (?, ?, ?, ?, ?, 'paid', ?, ?, ?)",
                (order_id, discord_id, req["name"], req["target"], amount, int(time.time()), share, share_to))
    conn.commit()
    return {"r": "ok", "bal": balance - amount, "share": share, "linked": linked}

def mc_handle_cancel(req):
    order_id = req["id"]
    cur.execute("SELECT discord_id, amount, status, share, share_to FROM mc_orders WHERE order_id=?", (order_id,))
    row = cur.fetchone()
    if row is None:
        # 주문이 늦게 도착하더라도 차감되지 않도록 취소 상태로 먼저 기록
        cur.execute("INSERT INTO mc_orders (order_id, amount, status, created_at) VALUES (?, 0, 'cancelled', ?)",
                    (order_id, int(time.time())))
        conn.commit()
        return {"r": "cancelled"}
    discord_id, amount, status, share, share_to = row
    if status == "paid":
        cur.execute("UPDATE points SET points = points + ? WHERE user_id=?", (amount, discord_id))
        # 받는 사람에게 준 몫 회수 (이미 써 버렸으면 남은 만큼만)
        if share and share_to and share_to.startswith("pending:"):
            cur.execute("UPDATE mc_pending SET amount = MAX(0, amount - ?) WHERE mc_uuid=?", (share, share_to[8:]))
        elif share and share_to:
            cur.execute("UPDATE points SET points = MAX(0, points - ?) WHERE user_id=?", (share, int(share_to)))
        cur.execute("UPDATE mc_orders SET status='refunded' WHERE order_id=?", (order_id,))
        conn.commit()
        return {"r": "refunded"}
    return {"r": status}

MC_HANDLERS = {"link": mc_handle_link, "donate": mc_handle_donate, "cancel": mc_handle_cancel}
MC_RESULT_TEXT = {
    "ok": "✅ 처리 완료", "bad_code": "❌ 잘못되거나 만료된 코드", "no_link": "❌ 연동되지 않은 계정",
    "no_money": "❌ 만두 부족", "refunded": "↩️ 환불 완료", "cancelled": "↩️ 취소 완료 (차감 없음)",
    "duplicate": "❌ 이미 처리된 주문", "error": "⚠️ 처리 오류",
}

@bot.listen("on_message")
async def mc_request_listener(message: discord.Message):
    global mc_session
    if MC_WEBHOOK_ID is None or message.webhook_id != MC_WEBHOOK_ID:
        return
    first_line, _, log_line = message.content.partition("\n")
    try:
        req = json.loads(first_line)
        handler = MC_HANDLERS[req["t"]]
    except (ValueError, KeyError, TypeError):
        return

    try:
        result = handler(req)
    except Exception:
        conn.rollback()
        print(f"[마크 연동 오류]\n{traceback.format_exc()}")
        result = {"r": "error"}

    content = f"{json.dumps(result)}\n{log_line} — {MC_RESULT_TEXT.get(result['r'], result['r'])}"
    try:
        if mc_session is None or mc_session.closed:
            mc_session = aiohttp.ClientSession()
        webhook = discord.Webhook.from_url(MC_WEBHOOK_URL, session=mc_session)
        await webhook.edit_message(message.id, content=content, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        # 답을 못 남기면 마크 서버가 시간 초과로 판단하고 환불을 요청함
        print(f"[마크 연동 응답 실패] {e}")

# ---------- 봇 시작 ----------
@bot.event
async def on_ready():
    if not voice_point_task.is_running():
        voice_point_task.start()

    cur.execute("SELECT bet_id, option_a, option_b, status, created_at, duration_seconds FROM bets WHERE status='open'")
    row = cur.fetchone()
    if row:
        bet_id, option_a, option_b, status, created_at, duration_seconds = row
        remaining = duration_seconds - (int(time.time()) - created_at)
        if remaining > 0:
            bot.add_view(BetView(bet_id, option_a, option_b))
            bot.loop.create_task(close_betting_after_delay(bet_id, remaining))

    restore_pending_temp_changes()

    try:
        synced = await bot.tree.sync()
        print(f"슬래시 명령어 {len(synced)}개 동기화 완료")
    except Exception as e:
        print(f"슬래시 명령어 동기화 실패: {e}")

    print("마인크래프트 연동: " + ("켜짐" if MC_WEBHOOK_ID else "꺼짐 (.env의 MC_WEBHOOK_URL 확인)"))
    print(f"{bot.user} 봇이 온라인 상태입니다! (버전 v{BOT_VERSION})")

client = bot
client.run(TOKEN)
