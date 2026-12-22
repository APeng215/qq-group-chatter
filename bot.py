import nonebot
from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter, Bot

from qq_group_chatter import health_monitor
from qq_group_chatter.agent.tools import setting
from qq_group_chatter.app import create_default_application
from qq_group_chatter.logging_config import configure_runtime_logging
from qq_group_chatter.memory_dashboard import setup_memory_dashboard
from qq_group_chatter.observability import hash_identifier, log_event
from qq_group_chatter.onebot_local_reply import install_local_reply_handler

transport = setting("QQ_TRANSPORT", "onebot").lower()
if transport == "milky":
    from qq_group_chatter.milky import MilkyAdapter
    nonebot.init(driver="~fastapi+~httpx+~websockets")
elif transport == "onebot":
    nonebot.init()
else:
    raise ValueError("QQ_TRANSPORT must be onebot or milky")
configure_runtime_logging()
driver = nonebot.get_driver()
driver.register_adapter(MilkyAdapter if transport == "milky" else OneBotV11Adapter)
nonebot.load_plugin("qq_group_chatter.plugins.chat")

from qq_group_chatter.plugins.chat import setup_orchestrator

monitor = None
application = create_default_application()
install_local_reply_handler(application.orchestrator.get_message)
setup_orchestrator(application.orchestrator)
setup_memory_dashboard(driver, application)


@driver.on_startup
async def start_services() -> None:
    global monitor
    monitor = await health_monitor.start(nonebot.get_bots, application, transport)
    try:
        await application.start()
    except BaseException as exc:
        log_event("startup_failed", error_type=type(exc).__name__)
        await health_monitor.stop(monitor)
        raise
    log_event("application_started")


@driver.on_bot_connect
async def connected(bot: Bot) -> None:
    log_event(f"{transport}_connected", bot_id_hash=hash_identifier(str(bot.self_id)))


@driver.on_bot_disconnect
async def disconnected(bot: Bot) -> None:
    log_event(f"{transport}_disconnected", bot_id_hash=hash_identifier(str(bot.self_id)))


@driver.on_shutdown
async def stop_services() -> None:
    log_event("application_stopping")
    try:
        await application.stop()
        log_event("application_stopped")
    finally:
        await health_monitor.stop(monitor)


if __name__ == "__main__":
    nonebot.run()
