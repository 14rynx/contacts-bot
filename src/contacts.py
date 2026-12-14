import logging
import os
import sys
from typing import Iterable

from preston import Preston
from requests.exceptions import HTTPError

from models import Character, ExternalContact

logger = logging.getLogger("discord.main.contacts")

# Standing to set for Contacts created by this bot
BOT_STANDING = float(os.getenv("STANDING", 5.5))
if BOT_STANDING in [-10, -5, 0, 5, 10] or not -10 <= BOT_STANDING <= 10:
    logger.error("The standing value must be within [-10, 10] and not a value able to set by players.")
    sys.exit(1)

# ESI limits on the number of contact ids per request
ESI_ADD_BATCH = 100
ESI_DELETE_BATCH = 20


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _to_ids(ids: Iterable) -> set[int]:
    return {int(i) for i in ids}


def add_character_contacts(preston: Preston, character_id, contacts_to_add: Iterable):
    """Add contacts for a character while not overwriting contacts with a higher standing."""
    contacts_to_add = _to_ids(contacts_to_add)

    contacts = preston.get_op(
        "get_characters_character_id_contacts",
        character_id=str(character_id)
    )

    existing_contacts = {int(c['contact_id']) for c in contacts if c.get('standing') > BOT_STANDING}
    contacts_to_add -= existing_contacts

    for batch in _chunks(sorted(contacts_to_add), ESI_ADD_BATCH):
        preston.post_op(
            'post_characters_character_id_contacts',
            path_data={
                "character_id": str(character_id),
                "standing": BOT_STANDING,
                "watched": False,
            },
            post_data=batch,
        )


def delete_character_contacts(preston: Preston, character_id, contacts_to_delete: Iterable):
    """Delete contacts for a character while keeping contacts not set by the bot."""
    contacts_to_delete = _to_ids(contacts_to_delete)

    contacts = preston.get_op(
        "get_characters_character_id_contacts",
        character_id=str(character_id)
    )

    bot_contacts = {
        int(c['contact_id']) for c in contacts
        if BOT_STANDING - 1e-3 <= c.get('standing') <= BOT_STANDING + 1e-3
    }
    # Only delete contacts that exist and carry the bot standing
    contacts_to_delete &= bot_contacts

    for batch in _chunks(sorted(contacts_to_delete), ESI_DELETE_BATCH):
        preston.delete_op(
            "delete_characters_character_id_contacts",
            path_data={
                "character_id": str(character_id),
                "contact_ids": batch,
            },
        )


def authenticate_character(preston: Preston, character: Character):
    """Return an authenticated Preston for the character, or None if its token is dead."""
    try:
        return preston.authenticate_from_token(character.token)
    except HTTPError as exp:
        if exp.response is not None and exp.response.status_code in (400, 401):
            logger.warning(f"Token for character {character.character_id} is no longer valid.")
            return None
        raise


def remove_contact(this_character: Character, preston: Preston):
    """Remove all contacts related to a character that is being unlinked."""
    other_ids = set()

    # Delete this character from the contacts of all other characters
    for character in Character.select().where(Character.character_id != str(this_character.character_id)):
        other_ids.add(character.character_id)
        authed_preston = authenticate_character(preston, character)
        if authed_preston is None:
            continue
        delete_character_contacts(authed_preston, character.character_id, {this_character.character_id})

    this_char_authed_preston = authenticate_character(preston, this_character)
    if this_char_authed_preston is None:
        return

    # Delete other registered characters and external contacts from this character
    external_ids = {e.contact_id for e in ExternalContact.select()}
    delete_character_contacts(this_char_authed_preston, this_character.character_id, other_ids | external_ids)


def add_contact(this_character: Character, preston: Preston):
    """Add all required contacts for a newly linked character."""
    character_ids = set()

    # Add this character to the contacts of all other characters
    for character in Character.select().where(Character.character_id != str(this_character.character_id)):
        authed_preston = authenticate_character(preston, character)
        if authed_preston is None:
            continue
        add_character_contacts(authed_preston, character.character_id, {this_character.character_id})
        character_ids.add(character.character_id)

    this_char_authed_preston = authenticate_character(preston, this_character)
    if this_char_authed_preston is None:
        return

    # Add other registered characters and external contacts to this character
    external_ids = {e.contact_id for e in ExternalContact.select()}
    add_character_contacts(this_char_authed_preston, this_character.character_id, character_ids | external_ids)


def add_external_contact(contact_id, preston: Preston):
    """Add an external contact to all characters."""
    for character in Character.select():
        authed_preston = authenticate_character(preston, character)
        if authed_preston is None:
            continue
        add_character_contacts(authed_preston, character.character_id, {contact_id})


def remove_external_contact(contact_id, preston: Preston):
    """Remove an external contact from all characters."""
    for character in Character.select():
        authed_preston = authenticate_character(preston, character)
        if authed_preston is None:
            continue
        delete_character_contacts(authed_preston, character.character_id, {contact_id})
