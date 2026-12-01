import asyncpg
import redis.asyncio as aioredis
from fastapi import Request

from claw.agent.registry import AgentRegistry
from claw.agent.router import RouterAgent
from claw.llm.client import OllamaClient
from claw.messaging.bus import MessageBus
from claw.observe import Observer


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.pool


def get_redis(request: Request) -> aioredis.Redis:
    return request.app.state.redis


def get_llm(request: Request) -> OllamaClient:
    return request.app.state.llm


def get_bus(request: Request) -> MessageBus:
    return request.app.state.bus


def get_registry(request: Request) -> AgentRegistry:
    return request.app.state.registry


def get_router_agent(request: Request) -> RouterAgent:
    return request.app.state.router_agent


def get_observer(request: Request) -> Observer:
    return request.app.state.observer
