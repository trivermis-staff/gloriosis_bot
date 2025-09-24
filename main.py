import discord
from discord import app_commands
import sqlite3
import asyncio
import itertools
from datetime import datetime
import time

# --- CONFIG ---
TOKEN = ""
GUILD_ID = 1416948794150490184  # Replace with your server ID
OWNER_ID = 1091772605972881568  # Replace with your Discord ID

ESCALATION_LEVELS = {
    1: "Helper",
    2: "Moderator",
    3: "Admin"
}

# --- STATUS ROTATION ---
status_list = [
    "Moderating the server",
    "Keeping your community safe",
    "Use /report to submit issues",
    "Managing members"
]
status_cycle = itertools.cycle(status_list)

# --- DATABASE SETUP ---
conn = sqlite3.connect("moderation.db")
cur = conn.cursor()

# Mutes table
cur.execute("""
CREATE TABLE IF NOT EXISTS mutes (
    user_id INTEGER,
    guild_id INTEGER,
    unmute_time INTEGER
)
""")

# Warns table
cur.execute("""
CREATE TABLE IF NOT EXISTS warns (
    user_id INTEGER,
    guild_id INTEGER,
    reason TEXT,
    timestamp INTEGER
)
""")

# Mod logs table
cur.execute("""
CREATE TABLE IF NOT EXISTS mod_logs (
    user_id INTEGER,
    moderator_id INTEGER,
    action TEXT,
    reason TEXT,
    timestamp INTEGER DEFAULT (strftime('%s','now'))
)
""")

# Log channels table
cur.execute("""
CREATE TABLE IF NOT EXISTS log_channels (
    guild_id INTEGER PRIMARY KEY,
    action_log_channel INTEGER,
    warn_log_channel INTEGER
)
""")


# Authorized roles table for permission system
cur.execute("""
CREATE TABLE IF NOT EXISTS authorized_roles (
    role_id INTEGER PRIMARY KEY,
    category TEXT   -- e.g., 'modlogs', 'ticket_claim', 'ticket_escalate', 'ban', 'kick', etc.
)
""")

# Tickets table
cur.execute("""
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    channel_id INTEGER,
    category TEXT,
    status TEXT DEFAULT 'open',
    claimed_by INTEGER,
    escalation_level INTEGER DEFAULT 0
)
""")

conn.commit()

# --- HELPERS ---
async def ensure_muted_role(guild: discord.Guild):
    muted_role = discord.utils.get(guild.roles, name="Muted")
    if not muted_role:
        muted_role = await guild.create_role(name="Muted", reason="Mute role for moderation bot")
        await muted_role.edit(position=guild.me.top_role.position - 1)
    for channel in guild.channels:
        try:
            await channel.set_permissions(muted_role, speak=False, send_messages=False, add_reactions=False)
        except discord.Forbidden:
            pass
    return muted_role

def get_channel_id(channel_type: str):
    cur.execute("SELECT channel_id FROM channels WHERE type=?", (channel_type,))
    row = cur.fetchone()
    return row[0] if row else None

async def log_action(action: str, user: discord.Member, moderator: discord.Member, reason: str):
    channel_id = get_channel_id("modlogs")
    if channel_id:
        channel = bot.get_channel(channel_id)
        if channel:
            embed = discord.Embed(title=f"Moderation Action: {action}", color=discord.Color.red())
            embed.add_field(name="User", value=f"{user} ({user.id})", inline=False)
            embed.add_field(name="Moderator", value=f"{moderator} ({moderator.id})", inline=False)
            embed.add_field(name="Reason", value=reason, inline=False)
            embed.timestamp = datetime.utcnow()
            await channel.send(embed=embed)

# --- BACKGROUND TASKS ---
async def rotate_status():
    await bot.wait_until_ready()
    while not bot.is_closed():
        current_status = next(status_cycle)
        await bot.change_presence(activity=discord.Game(name=current_status))
        await asyncio.sleep(30)

async def check_expired_mutes():
    await bot.wait_until_ready()
    while not bot.is_closed():
        now = int(time.time())
        cur.execute("SELECT user_id, guild_id FROM mutes WHERE unmute_time <= ?", (now,))
        rows = cur.fetchall()
        for user_id, guild_id in rows:
            guild = bot.get_guild(guild_id)
            if guild:
                member = guild.get_member(user_id)
                if member:
                    muted_role = discord.utils.get(guild.roles, name="Muted")
                    if muted_role in member.roles:
                        await member.remove_roles(muted_role, reason="Temporary mute expired")
            cur.execute("DELETE FROM mutes WHERE user_id=? AND guild_id=?", (user_id, guild_id))
            conn.commit()
        await asyncio.sleep(30)

# --- DISCORD CLIENT ---
class ModBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.loop.create_task(rotate_status())
        self.loop.create_task(check_expired_mutes())

bot = ModBot()

# --- TICKET BUTTONS ---
class TicketView(discord.ui.View):
    def __init__(self, ticket_id):
        super().__init__(timeout=None)
        self.ticket_id = ticket_id

    @discord.ui.button(label="🎟️ Claim Ticket", style=discord.ButtonStyle.primary, custom_id="claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        cur.execute("SELECT claimed_by FROM tickets WHERE ticket_id = ?", (self.ticket_id,))
        row = cur.fetchone()
        if row and row[0]:
            await interaction.followup.send("❌ This ticket is already claimed.", ephemeral=True)
            return

        cur.execute("UPDATE tickets SET claimed_by = ? WHERE ticket_id = ?", (interaction.user.id, self.ticket_id))
        conn.commit()

        if interaction.message.embeds:
            embed = interaction.message.embeds[0]
            embed.set_field_at(0, name="Claimed By", value=interaction.user.mention, inline=False)
            button.disabled = True
            await interaction.message.edit(embed=embed, view=self)

        await interaction.followup.send("✅ You have claimed this ticket!", ephemeral=True)

    @discord.ui.button(label="🔼 Escalate Ticket", style=discord.ButtonStyle.secondary, custom_id="escalate")
    async def escalate(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        cur.execute("SELECT claimed_by, escalation_level FROM tickets WHERE ticket_id = ?", (self.ticket_id,))
        row = cur.fetchone()
        if not row or row[0] != interaction.user.id:
            await interaction.followup.send("❌ Only the assigned staff can escalate this ticket.", ephemeral=True)
            return

        current_level = row[1]
        max_level = max(ESCALATION_LEVELS.keys())
        if current_level >= max_level:
            await interaction.followup.send(f"⚠️ Ticket is already at the highest escalation level ({current_level}).", ephemeral=True)
            return

        new_level = current_level + 1
        cur.execute("UPDATE tickets SET escalation_level = ? WHERE ticket_id = ?", (new_level, self.ticket_id))
        conn.commit()

        if interaction.message.embeds:
            embed = interaction.message.embeds[0]
            embed.set_field_at(1, name="Escalation Level", value=str(new_level), inline=False)
            await interaction.message.edit(embed=embed, view=self)

        await interaction.followup.send(
            f"📤 Ticket escalated to level {new_level} staff ({ESCALATION_LEVELS[new_level]}).",
            ephemeral=True
        )
        
        
# --- TICKET COMMANDS ---
@bot.tree.command(name="ticket", description="Create a support ticket")
@app_commands.describe(category="The type of ticket", reason="Why you are creating the ticket")
async def ticket(interaction: discord.Interaction, category: str, reason: str):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    user = interaction.user

    ticket_channel = await guild.create_text_channel(
        name=f"ticket-{user.name}",
        category=None,
        overwrites={
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(view_channel=True, send_messages=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True)
        }
    )

    cur.execute("""
        INSERT INTO tickets (guild_id, user_id, channel_id, category, status)
        VALUES (?, ?, ?, ?, 'open')
    """, (guild.id, user.id, ticket_channel.id, category))
    conn.commit()
    ticket_id = cur.lastrowid

    embed = discord.Embed(
        title=f"Ticket #{ticket_id}",
        description=f"📩 Ticket created by {user.mention}\n**Category:** {category}\n**Reason:** {reason}\n\nStaff will assist you shortly.",
        color=discord.Color.blue()
    )
    embed.add_field(name="Claimed By", value="None", inline=False)
    embed.add_field(name="Escalation Level", value="0", inline=False)

    view = TicketView(ticket_id)
    await ticket_channel.send(embed=embed, view=view)
    await interaction.followup.send(f"✅ Your ticket has been created: {ticket_channel.mention}", ephemeral=True)

# --- Claim Ticket Slash Command ---
@bot.tree.command(name="claimticket", description="Claim a ticket so only you handle it")
@app_commands.describe(ticket_id="The ID of the ticket you want to claim")
async def claimticket(interaction: discord.Interaction, ticket_id: int):
    await interaction.response.defer(ephemeral=True)
    cur.execute("SELECT claimed_by, channel_id, status FROM tickets WHERE ticket_id=? AND guild_id=?",
                (ticket_id, interaction.guild.id))
    row = cur.fetchone()
    if not row:
        await interaction.followup.send("❌ Ticket not found.", ephemeral=True)
        return

    claimed_by, channel_id, status = row
    if status == "closed":
        await interaction.followup.send("⚠️ This ticket is already closed.", ephemeral=True)
        return
    if claimed_by:
        msg = "ℹ️ You already claimed this ticket." if claimed_by == interaction.user.id else "❌ This ticket has already been claimed by another staff member."
        await interaction.followup.send(msg, ephemeral=True)
        return

    cur.execute("UPDATE tickets SET claimed_by=? WHERE ticket_id=?", (interaction.user.id, ticket_id))
    conn.commit()
    channel = interaction.guild.get_channel(channel_id)
    if channel:
        embed = discord.Embed(
            title="🎟️ Ticket Claimed",
            description=f"Ticket **#{ticket_id}** has been claimed by {interaction.user.mention}.",
            color=discord.Color.green()
        )
        await channel.send(embed=embed)

    await interaction.followup.send(f"✅ You have claimed Ticket #{ticket_id}.", ephemeral=True)

# --- Escalate Slash Command ---
@bot.tree.command(name="escalate", description="Escalate a ticket to the next staff level")
@app_commands.describe(ticket_id="The ID of the ticket you want to escalate")
async def escalate(interaction: discord.Interaction, ticket_id: int):
    await interaction.response.defer(ephemeral=True)
    cur.execute("SELECT escalation_level, channel_id, claimed_by FROM tickets WHERE ticket_id=? AND guild_id=?",
                (ticket_id, interaction.guild.id))
    row = cur.fetchone()
    if not row:
        await interaction.followup.send("❌ Ticket not found.", ephemeral=True)
        return

    current_level, channel_id, claimed_by = row
    if claimed_by != interaction.user.id:
        await interaction.followup.send("❌ You must claim this ticket before escalating it.", ephemeral=True)
        return

    new_level = current_level + 1
    if new_level not in ESCALATION_LEVELS:
        await interaction.followup.send("⚠️ This ticket is already at the highest escalation level.", ephemeral=True)
        return

    cur.execute("UPDATE tickets SET escalation_level=? WHERE ticket_id=?", (new_level, ticket_id))
    conn.commit()
    channel = interaction.guild.get_channel(channel_id)
    if channel:
        embed = discord.Embed(
            title="📈 Ticket Escalated",
            description=f"Ticket **#{ticket_id}** escalated to **Level {new_level} ({ESCALATION_LEVELS[new_level]})**.",
            color=discord.Color.orange()
        )
        await channel.send(embed=embed)

    await interaction.followup.send(f"✅ Ticket #{ticket_id} escalated to Level {new_level}.", ephemeral=True)

# --- MODERATION COMMANDS ---
async def is_owner(interaction: discord.Interaction):
    return interaction.user.id == OWNER_ID


async def is_owner(interaction: discord.Interaction):
    return interaction.user.id == OWNER_ID

@bot.tree.command(name="mute", description="Mute a user for a specified duration")
@app_commands.describe(user="User to mute", duration="Duration in minutes (optional)")
async def mute(interaction: discord.Interaction, user: discord.Member, duration: int = None):
    await interaction.response.defer(ephemeral=True)
    if not interaction.user.guild_permissions.manage_roles:
        await interaction.followup.send("❌ You do not have permission.", ephemeral=True)
        return
    muted_role = await ensure_muted_role(interaction.guild)
    await user.add_roles(muted_role, reason=f"Muted by {interaction.user}")
    if duration:
        unmute_time = int(time.time()) + duration * 60
        cur.execute("INSERT OR REPLACE INTO mutes (user_id, guild_id, unmute_time) VALUES (?, ?, ?)",
                    (user.id, interaction.guild.id, unmute_time))
        conn.commit()
        await interaction.followup.send(f"✅ {user.mention} has been muted for {duration} minutes.", ephemeral=True)
    else:
        await interaction.followup.send(f"✅ {user.mention} has been muted indefinitely.", ephemeral=True)

@bot.tree.command(name="unmute", description="Unmute a member")
@app_commands.describe(user="User to unmute")
async def unmute(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True)
    muted_role = discord.utils.get(interaction.guild.roles, name="Muted")
    if not muted_role or muted_role not in user.roles:
        await interaction.followup.send(f"ℹ️ {user.mention} is not muted.", ephemeral=True)
        return
    await user.remove_roles(muted_role, reason=f"Unmuted by {interaction.user}")
    cur.execute("DELETE FROM mutes WHERE user_id=? AND guild_id=?", (user.id, interaction.guild.id))
    conn.commit()
    await interaction.followup.send(f"✅ {user.mention} has been unmuted.", ephemeral=True)



# ---- WARN ----
@bot.tree.command(name="warn", description="Warn a member")
@app_commands.describe(user="User to warn", reason="Reason for the warning")
async def warn(interaction: discord.Interaction, user: discord.Member, reason: str):
    await interaction.response.defer(ephemeral=True)
    if not interaction.user.guild_permissions.manage_messages:
        await interaction.followup.send("❌ You do not have permission.", ephemeral=True)
        return

    cur.execute("INSERT INTO mod_logs (user_id, moderator_id, action, reason) VALUES (?, ?, ?, ?)",
                (user.id, interaction.user.id, "Warn", reason))
    conn.commit()
    await interaction.followup.send(f"✅ {user.mention} has been warned for: {reason}", ephemeral=True)
    await log_action("Warn", user, interaction.user, reason)

# ---- KICK ----
@bot.tree.command(name="kick", description="Kick a member")
@app_commands.describe(user="User to kick", reason="Reason for kick")
async def kick(interaction: discord.Interaction, user: discord.Member, reason: str):
    await interaction.response.defer(ephemeral=True)
    if not interaction.user.guild_permissions.kick_members:
        await interaction.followup.send("❌ You do not have permission to kick members.", ephemeral=True)
        return
    await user.kick(reason=reason)
    cur.execute("INSERT INTO mod_logs (user_id, moderator_id, action, reason) VALUES (?, ?, ?, ?)",
                (user.id, interaction.user.id, "Kick", reason))
    conn.commit()
    await interaction.followup.send(f"✅ {user.mention} has been kicked for: {reason}", ephemeral=True)
    await log_action("Kick", user, interaction.user, reason)

# ---- BAN ----
@bot.tree.command(name="ban", description="Ban a member")
@app_commands.describe(user="User to ban", reason="Reason for ban")
async def ban(interaction: discord.Interaction, user: discord.Member, reason: str):
    await interaction.response.defer(ephemeral=True)
    if not interaction.user.guild_permissions.ban_members:
        await interaction.followup.send("❌ You do not have permission to ban members.", ephemeral=True)
        return
    await user.ban(reason=reason)
    cur.execute("INSERT INTO mod_logs (user_id, moderator_id, action, reason) VALUES (?, ?, ?, ?)",
                (user.id, interaction.user.id, "Ban", reason))
    conn.commit()
    await interaction.followup.send(f"✅ {user.mention} has been banned for: {reason}", ephemeral=True)
    await log_action("Ban", user, interaction.user, reason)

# ---- CLEAR ----
@bot.tree.command(name="clear", description="Clear messages")
@app_commands.describe(amount="Number of messages to delete")
async def clear(interaction: discord.Interaction, amount: int):
    await interaction.response.defer(ephemeral=True)
    if not interaction.user.guild_permissions.manage_messages:
        await interaction.followup.send("❌ You do not have permission.", ephemeral=True)
        return
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"✅ Deleted {len(deleted)} messages.", ephemeral=True)

# ---- CHECK ----
@bot.tree.command(name="check", description="Check a member's warns")
@app_commands.describe(user="User to check")
async def check(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True)
    cur.execute("SELECT action, reason, timestamp FROM mod_logs WHERE user_id=? ORDER BY timestamp DESC", (user.id,))
    rows = cur.fetchall()
    if not rows:
        await interaction.followup.send(f"ℹ️ {user.mention} has no moderation history.", ephemeral=True)
        return
    embed = discord.Embed(title=f"Moderation History for {user}", color=discord.Color.blurple())
    for action, reason, timestamp in rows[-10:]:
        time_str = datetime.utcfromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
        embed.add_field(name=action, value=f"{reason} | {time_str}", inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


# ------------------------
# --- UTILITY COMMANDS ---
# ------------------------



# ADD ROLE

@bot.tree.command(name="addrole", description="Add a role to a permission category")
@app_commands.describe(role="Role to authorize", category="Command or action category")
async def addrole(interaction: discord.Interaction, role: discord.Role, category: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ Only administrators can configure role permissions.", ephemeral=True)
        return

    cur.execute("INSERT OR REPLACE INTO authorized_roles (role_id, category) VALUES (?, ?)", (role.id, category))
    conn.commit()
    await interaction.response.send_message(f"✅ {role.mention} has been added to the '{category}' permission list.", ephemeral=True)



# REMOVE ROLE

@bot.tree.command(name="removerole", description="Remove a role from a permission category")
@app_commands.describe(role="Role to remove", category="Command or action category")
async def removerole(interaction: discord.Interaction, role: discord.Role, category: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ Only administrators can modify role permissions.", ephemeral=True)
        return

    cur.execute("DELETE FROM authorized_roles WHERE role_id=? AND category=?", (role.id, category))
    conn.commit()
    await interaction.response.send_message(f"✅ {role.mention} has been removed from the '{category}' permission list.", ephemeral=True)





# --- EVENTS ---
@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user}")
    guild = discord.Object(id=GUILD_ID)
    bot.tree.copy_global_to(guild=guild)
    await bot.tree.sync(guild=guild)
    await bot.tree.sync()

@bot.event
async def on_member_join(member: discord.Member):
    channel_id = get_channel_id("modlogs")
    if channel_id:
        channel = bot.get_channel(channel_id)
        if channel:
            await channel.send(f"✅ Member joined: {member} ({member.id})")

@bot.event
async def on_member_remove(member: discord.Member):
    channel_id = get_channel_id("modlogs")
    if channel_id:
        channel = bot.get_channel(channel_id)
        if channel:
            await channel.send(f"❌ Member left: {member} ({member.id})")

# --- ERROR HANDLER ---
from discord.app_commands import AppCommandError

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("❌ You do not have permission to use this command.", ephemeral=True)

# --- RUN BOT ---
bot.run(TOKEN)
