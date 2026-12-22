"""Cosmos NoSQL adapter: an ETag guards the complete run aggregate."""

from copy import deepcopy

from azure.core import MatchConditions
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)

from .state import Conflict, NotFound


class CosmosStore:
    def __init__(self, container):
        self.container = container

    def read(self, key):
        try:
            return self.container.read_item(item=key, partition_key=key)
        except CosmosResourceNotFoundError as error:
            raise NotFound(key) from error

    def change(self, key, mutate, *, create=False):
        for _ in range(12):
            try:
                existing = self.read(key)
            except NotFound:
                if not create:
                    raise
                existing = None
            doc = ({k: deepcopy(v) for k, v in existing.items() if not k.startswith("_")}
                   if existing else {"id": key, "runId": key})
            result = mutate(doc)
            if existing and all(existing.get(k) == v for k, v in doc.items()):
                return result
            try:
                if existing:
                    self.container.replace_item(item=key, body=doc, etag=existing["_etag"],
                                                match_condition=MatchConditions.IfNotModified)
                else:
                    self.container.create_item(body=doc)
                return result
            except (CosmosAccessConditionFailedError, CosmosResourceExistsError):
                continue
        raise Conflict("Cosmos run was updated concurrently; retry the request")
