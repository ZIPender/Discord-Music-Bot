import asyncio
import json
import os
from typing import Any, Dict, List, Optional


class PlaylistStore:
    """Simple JSON-backed playlist storage per Discord user."""

    def __init__(self, storage_path: str = "data/playlists.json") -> None:
        self.storage_path = storage_path
        self._lock = asyncio.Lock()
        os.makedirs(os.path.dirname(self.storage_path), exist_ok=True)
        if not os.path.exists(self.storage_path):
            with open(self.storage_path, "w", encoding="utf-8") as handle:
                json.dump({}, handle)

    async def _read(self) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
        async with self._lock:
            with open(self.storage_path, "r", encoding="utf-8") as handle:
                return json.load(handle)

    async def _write(self, data: Dict[str, Dict[str, List[Dict[str, Any]]]]) -> None:
        async with self._lock:
            with open(self.storage_path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)

    async def list_playlists(self, user_id: int) -> Dict[str, List[Dict[str, Any]]]:
        data = await self._read()
        return data.get(str(user_id), {})

    async def create_playlist(self, user_id: int, name: str) -> bool:
        name = name.strip()
        if not name:
            return False
        data = await self._read()
        user_playlists = data.setdefault(str(user_id), {})
        if name in user_playlists:
            return False
        user_playlists[name] = []
        await self._write(data)
        return True

    async def delete_playlist(self, user_id: int, name: str) -> bool:
        data = await self._read()
        user_playlists = data.get(str(user_id), {})
        if name not in user_playlists:
            return False
        del user_playlists[name]
        await self._write(data)
        return True

    async def add_tracks(self, user_id: int, name: str, tracks: List[Dict[str, Any]]) -> bool:
        if not tracks:
            return False
        data = await self._read()
        user_playlists = data.setdefault(str(user_id), {})
        if name not in user_playlists:
            return False
        user_playlists[name].extend(tracks)
        await self._write(data)
        return True

    async def add_track(
        self,
        user_id: int,
        name: str,
        *,
        query: str,
        title: str,
        source: Optional[str] = None,
        thumbnail: Optional[str] = None,
        duration: Optional[int] = None,
        user_query: Optional[str] = None,
    ) -> bool:
        payload: Dict[str, Any] = {"query": query, "title": title}
        if source:
            payload["source"] = source
        if thumbnail:
            payload["thumbnail"] = thumbnail
        if duration is not None:
            payload["duration"] = duration
        if user_query:
            payload["user_query"] = user_query
        return await self.add_tracks(user_id, name, [payload])

    async def remove_track(self, user_id: int, name: str, index: int) -> Optional[Dict[str, Any]]:
        data = await self._read()
        user_playlists = data.get(str(user_id), {})
        if name not in user_playlists:
            return None
        tracks = user_playlists[name]
        if not 0 <= index < len(tracks):
            return None
        removed = tracks.pop(index)
        await self._write(data)
        return removed

    async def get_playlist(self, user_id: int, name: str) -> Optional[List[Dict[str, Any]]]:
        playlists = await self.list_playlists(user_id)
        return playlists.get(name)
