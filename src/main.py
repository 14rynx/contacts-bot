import asyncio
import logging
import os
import secrets
from typing import Literal

import discord
from discord import Interaction, app_commands
from discord.ext import commands
from preston import Preston

from callback_server import start_callback_server
from contacts import add_contact, remove_contact, add_external_contact, remove_external_contact, \
    authenticate_character
from models import initialize_database, User, Challenge, Character, ExternalContact
from utils import lookup, command_error_handler

# Configure the logger
logger = logging.getLogger('discord.main')
logger.setLevel(logging.INFO)

# Initialize the database
initialize_database()

ADMIN_ID = int(os.environ["ADMIN"])


def token_callback(preston):
    character_id = preston.whoami()["character_id"]
    character = Character.get_or_none(Character.character_id == str(character_id))
    if character is None:
        # Character is not (or no longer) stored, e.g. during its first authentication
        return
    character.token = preston.refresh_token
    character.save()


# Setup ESI connection
base_preston = Preston(
    user_agent="Contacts organizing discord bot by larynx.austrene@gmail.com",
    client_id=os.environ["CCP_CLIENT_ID"],
    client_secret=os.environ["CCP_SECRET_KEY"],
    callback_url=os.environ["CCP_REDIRECT_URI"],
    scope="esi-characters.read_contacts.v1 esi-characters.write_contacts.v1",
    refresh_token_callback=token_callback,
)


def is_admin(interaction: Interaction) -> bool:
    return interaction.user.id == ADMIN_ID


def public_character_name(character_id) -> str:
    """Look up a character name without authentication."""
    try:
        return base_preston.get_op("get_characters_character_id", character_id=str(character_id)).get("name")
    except Exception:
        logger.warning(f"Could not look up name of character {character_id}", exc_info=True)
        return str(character_id)


def resolve_characters(characters) -> tuple[list[str], list[str]]:
    """Return (names of characters with working tokens, names of characters with broken tokens)."""
    names, dead_names = [], []
    for character in characters:
        authed_preston = authenticate_character(base_preston, character)
        if authed_preston is None:
            dead_names.append(public_character_name(character.character_id))
        else:
            names.append(authed_preston.whoami()["character_name"])
    return names, dead_names


class ContactsBot(commands.Bot):
    async def setup_hook(self):
        # Runs once on startup, unlike on_ready which fires on every reconnect
        await start_callback_server(base_preston, add_contact)
        try:
            synced = await self.tree.sync()
            logger.info(f"Synced {len(synced)} slash commands.")
        except Exception as e:
            logger.error(f"Failed to sync commands: {e}", exc_info=True)


# Setup Discord
intents = discord.Intents.default()
bot = ContactsBot(command_prefix="/", intents=intents)


@bot.event
async def on_ready():
    logger.info(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.tree.command(name="info", description="Returns a list of currently registered users and characters.")
@command_error_handler
async def info(interaction: discord.Interaction):
    """Returns a list of currently registered users and characters."""
    if not is_admin(interaction):
        await interaction.response.send_message("You do not have rights to display all info.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    user_responses = []
    dead_characters = []
    users = list(User.select())
    if not users:
        user_responses.append("<no users registered>")
    else:
        for user in users:
            names, dead_names = await asyncio.to_thread(resolve_characters, list(user.characters))
            dead_characters.extend(f" - {name}" for name in dead_names)

            if names:
                character_names_body = "\n".join(f" - {name}" for name in names)
            else:
                character_names_body = "<no authorized characters>"
            user_responses.append(f"### User <@{user.user_id}>\n{character_names_body}")

    user_responses_body = "## Users\n" + "\n".join(user_responses)

    if dead_characters:
        dead_character_response_body = "\n## Characters with broken permissions\n"
        dead_character_response_body += "\n".join(dead_characters)
    else:
        dead_character_response_body = ""

    # Deal with externally linked Characters, Corporations or Alliances
    external_response = []
    external_ids = [int(e.contact_id) for e in ExternalContact.select()]
    if not external_ids:
        external_response.append("<no external contacts>")
    else:
        results = []
        for i in range(0, len(external_ids), 1000):
            results += await asyncio.to_thread(
                base_preston.post_op,
                "post_universe_names",
                path_data={"datasource": "tranquility"},  # Added because Preston is broken
                post_data=external_ids[i:i + 1000],
            )

        for external_type in ["character", "corporation", "alliance"]:
            externals_per_type = [
                f" - {result.get('name')}" for result in results if result.get("category") == external_type
            ]

            if externals_per_type:
                external_type_body = "\n".join(externals_per_type)
            else:
                external_type_body = f"<no authorized {external_type}s>"

            external_response.append(f"### External {external_type.capitalize()}s\n{external_type_body}")

    external_response_body = "\n## Externals\n" + "\n".join(external_response)

    response = f"{user_responses_body}{dead_character_response_body}{external_response_body}"

    await interaction.followup.send(response, ephemeral=True)


@bot.tree.command(name="characters", description="Displays your currently authorized characters.")
@command_error_handler
async def characters(interaction: discord.Interaction):
    user = User.get_or_none(User.user_id == str(interaction.user.id))
    if user is None:
        await interaction.response.send_message("You are not a registered user.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    names, dead_names = await asyncio.to_thread(resolve_characters, list(user.characters))

    if names:
        character_names_body = "## Characters\n" + "\n".join(f"- {name}" for name in names)
    else:
        character_names_body = "<no authorized characters>"

    if dead_names:
        dead_character_response_body = "\n## Characters with broken permissions\n"
        dead_character_response_body += "\n".join(f"- {name}" for name in dead_names)
    else:
        dead_character_response_body = ""

    response = f"{character_names_body}{dead_character_response_body}"

    await interaction.followup.send(response, ephemeral=True)


@bot.tree.command(name="invite", description="Adds a user to be able to register characters.")
@command_error_handler
async def invite(interaction: Interaction, member: discord.Member):
    """Slash command to invite a user to register characters."""
    if not is_admin(interaction):
        await interaction.response.send_message("You do not have rights to invite users.", ephemeral=True)
        return

    user, created = User.get_or_create(user_id=str(member.id))

    if created:
        await interaction.response.send_message(f"Invited {member.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message(f"{member.mention} was already invited.", ephemeral=True)


@bot.tree.command(name="kick", description="Removes a user and their characters from contacts.")
@command_error_handler
async def kick(interaction: Interaction, member: discord.Member):
    """Slash command to remove a user and their characters from the system."""
    if not is_admin(interaction):
        await interaction.response.send_message("You do not have rights to kick users.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    user = User.get_or_none(User.user_id == str(member.id))
    if user is None:
        await interaction.followup.send("User not found.", ephemeral=True)
        return

    removed_character_names = []
    for character in list(user.characters):
        character_name = await asyncio.to_thread(public_character_name, character.character_id)
        await asyncio.to_thread(remove_contact, character, base_preston)
        character.delete_instance()
        removed_character_names.append(character_name)

    Challenge.delete().where(Challenge.user == user).execute()
    user.delete_instance()

    response = f"Removed the user <@{member.id}> and their characters:\n"
    for character_name in removed_character_names:
        response += f" - {character_name}\n"

    await interaction.followup.send(response, ephemeral=True)


@bot.tree.command(name="auth", description="Sends you an authorization link for characters.")
@command_error_handler
async def auth(interaction: Interaction):
    secret_state = secrets.token_urlsafe(60)

    user = User.get_or_none(User.user_id == str(interaction.user.id))
    if user is None:
        await interaction.response.send_message(
            f"You do not have access to this bot, contact <@{ADMIN_ID}> to get access.",
            ephemeral=True,
        )
        return

    Challenge.delete().where(Challenge.user == user).execute()
    Challenge.create(user=user, state=secret_state)

    full_link = f"{base_preston.get_authorize_url(secret_state)}"
    await interaction.response.send_message(
        f"Use this [authentication link]({full_link}) to authorize your characters.", ephemeral=True)


@bot.tree.command(
    name="revoke",
    description="Revokes ESI access for your characters."
)
@app_commands.describe(
    character_name="Name of the character to revoke, revoke all if empty."
)
@command_error_handler
async def revoke(interaction: Interaction, character_name: str | None = None):
    await interaction.response.defer(ephemeral=True)

    user = User.get_or_none(User.user_id == str(interaction.user.id))

    if user is None:
        await interaction.followup.send(
            "You did not have any authorized characters in the first place.", ephemeral=True
        )
        return

    if character_name is None:
        for character in list(user.characters):
            await asyncio.to_thread(remove_contact, character, base_preston)
            character.delete_instance()

        # Keep the user registered so they can link characters again without a new invite
        await interaction.followup.send("Successfully revoked access to all your characters.", ephemeral=True)
        return

    try:
        character_id = await lookup(base_preston, character_name, return_type="characters")
    except ValueError:
        await interaction.followup.send(f"Args `{character_name}` could not be parsed or looked up.", ephemeral=True)
        return

    character = user.characters.where(Character.character_id == str(character_id)).first()
    if not character:
        await interaction.followup.send("You have no character with that name linked.", ephemeral=True)
        return

    await asyncio.to_thread(remove_contact, character, base_preston)
    character.delete_instance()
    await interaction.followup.send(f"Successfully removed {character_name}.", ephemeral=True)


@bot.tree.command(
    name="add_external",
    description="Add an external character, corporation, or alliance to contacts."
)
@app_commands.describe(
    entity_type="Type of entity to add.",
    entity_name="Name of the character, corporation, or alliance to add."
)
@command_error_handler
async def add_external(
        interaction: Interaction,
        entity_type: Literal["character", "corporation", "alliance"],
        entity_name: str
):
    await interaction.response.defer(ephemeral=True)

    if not is_admin(interaction):
        await interaction.followup.send("You do not have rights to add external contacts.", ephemeral=True)
        return

    try:
        contact_id = await lookup(base_preston, entity_name, return_type=entity_type + "s")
    except ValueError:
        await interaction.followup.send(f"Args `{entity_name}` could not be parsed or looked up.", ephemeral=True)
        return

    contact, created = ExternalContact.get_or_create(contact_id=str(contact_id))

    await asyncio.to_thread(add_external_contact, contact_id, base_preston)

    if created:
        await interaction.followup.send(f"Successfully added {entity_name} as a contact.", ephemeral=True)
    else:
        await interaction.followup.send(f"Successfully re-added {entity_name} as a contact.", ephemeral=True)


@bot.tree.command(
    name="remove_external",
    description="Remove an external (unauthenticated) character / corporation / alliance from contacts."
)
@app_commands.describe(
    entity_type="Type of entity to remove.",
    entity_name="Name of the character, corporation, or alliance to remove."
)
@command_error_handler
async def remove_external(
        interaction: Interaction,
        entity_type: Literal["character", "corporation", "alliance"],
        entity_name: str
):
    await interaction.response.defer(ephemeral=True)

    if not is_admin(interaction):
        await interaction.followup.send("You do not have rights to remove external contacts.", ephemeral=True)
        return

    try:
        contact_id = await lookup(base_preston, entity_name, return_type=entity_type + "s")
    except ValueError:
        await interaction.followup.send(f"Args `{entity_name}` could not be parsed or looked up.", ephemeral=True)
        return

    contact = ExternalContact.get_or_none(ExternalContact.contact_id == str(contact_id))

    if contact is None:
        await interaction.followup.send(
            f"{entity_name} was not added and thus can not be removed.", ephemeral=True
        )
        return

    await asyncio.to_thread(remove_external_contact, contact_id, base_preston)

    contact.delete_instance()
    await interaction.followup.send(f"Successfully removed {entity_name}.", ephemeral=True)


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"])
