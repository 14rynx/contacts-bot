import asyncio
import logging

from aiohttp import web
from preston import Preston

from models import User, Character, Challenge

# Configure the logger
logger = logging.getLogger('callback')
logger.setLevel(logging.INFO)

# Keep references to background tasks so they are not garbage collected
_background_tasks = set()


def _log_task_result(task: asyncio.Task):
    _background_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("Failed to add contacts for new character", exc_info=task.exception())


async def start_callback_server(preston: Preston, add_contacts, port: int = 80) -> web.AppRunner:
    """Start the ESI callback web server once and return its runner."""
    routes = web.RouteTableDef()

    @routes.get('/')
    async def hello(request):
        return web.Response(text="Contacts Bot Callback Server")

    @routes.get('/callback/')
    async def callback(request):
        # Get the code and state from the login process
        code = request.query.get('code')
        state = request.query.get('state')

        # Verify the state and get the user ID
        challenge = Challenge.get_or_none(Challenge.state == state) if state else None
        if not challenge:
            logger.warning("Failed to verify challenge")
            return web.Response(text="Authentication failed: State mismatch", status=403)

        # A challenge may only be used once
        user = User.get_or_none(User.user_id == challenge.user_id)
        challenge.delete_instance()

        if user is None:
            return web.Response(text="You are not allowed to link characters!", status=403)

        # Authenticate using the code
        try:
            auth = await asyncio.to_thread(preston.authenticate, code)
            character_data = await asyncio.to_thread(auth.whoami)
        except Exception as e:
            logger.error(e, exc_info=True)
            logger.warning("Failed to verify token")
            return web.Response(text="Authentication failed!", status=403)

        character_id = str(character_data["character_id"])
        character_name = character_data["character_name"]

        # Create or update the character, it may previously have belonged to another user
        character = Character.get_or_none(Character.character_id == character_id)
        created = character is None
        if created:
            character = Character.create(character_id=character_id, user=user, token=auth.refresh_token)
        else:
            character.user = user
            character.token = auth.refresh_token
            character.save()

        task = asyncio.create_task(asyncio.to_thread(add_contacts, character, preston))
        _background_tasks.add(task)
        task.add_done_callback(_log_task_result)

        logger.info(f"Added character {character_id}")
        if created:
            return web.Response(text=f"Successfully authenticated {character_name}!")
        else:
            return web.Response(text=f"Successfully re-authenticated {character_name}!")

    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, port=port)
    await site.start()
    logger.info(f"Callback server listening on port {port}")
    return runner
