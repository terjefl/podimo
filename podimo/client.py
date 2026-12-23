import asyncio
import logging

from podimo.utils import generateHeaders as gHdrs, async_wrap

GRAPHQL_URL = "https://podimo.com/graphql"

# Logins per client, i.e. per harvest: the first, plus one more for a harvest retry. Keeps
# a rejected token or password from causing one login attempt per podcast.
MAX_LOGINS = 2


class Unauthorized(RuntimeError):
    """Podimo rejected the token (or the credentials)."""


def is_unauthorized(errors) -> bool:
    """True if a GraphQL error carries extensions.exception.code "unauthorized"."""
    for error in errors if isinstance(errors, list) else []:
        try:
            if error["extensions"]["exception"]["code"] == "unauthorized":
                return True
        except (KeyError, TypeError):
            pass
    return False


class PodimoClient:
    def __init__(self, username: str, password: str, region: str, locale: str):
        self.username = username
        self.password = password
        self.region = region
        self.locale = locale
        self.token = None
        self.scraper = None
        self.logins = 0
        self.on_login = None  # called with the new token after each successful login

    def generateHeaders(self, authorization):
        return gHdrs(authorization, self.locale)

    def errorSummary(self, errors) -> str:
        """The GraphQL error messages as " (a; b)", or "". Ends up on the public /status, so no email."""
        if not isinstance(errors, list):
            return ""
        messages = [str(e["message"]) for e in errors if isinstance(e, dict) and e.get("message")]
        summary = " ".join("; ".join(dict.fromkeys(messages)).split())
        if self.username:
            summary = summary.replace(self.username, "<email>")
        return f" ({summary[:200]})" if summary else ""

    async def post(self, headers, query, variables):
        for attempt in range(5):
            response = await async_wrap(self.scraper.post)(
                GRAPHQL_URL,
                headers=headers,
                json={"query": query, "variables": variables},
                timeout=(6.05, 30),
            )
            if response is None:
                raise RuntimeError(f"No response for query: {query.strip()[:40]}...")
            if response.status_code == 429:
                wait = 10 * (attempt + 1)
                logging.warning(f"Podimo rate limited (429), retrying in {wait}s...")
                await asyncio.sleep(wait)
                continue
            if response.status_code != 200:
                raise RuntimeError(f"Podimo returned {response.status_code} for query: {query.strip()[:40]}...")
            body = response.json()
            result = body.get("data")
            if result is None:
                reason = self.errorSummary(body.get("errors"))
                error = Unauthorized if is_unauthorized(body.get("errors")) else RuntimeError
                raise error(f"Podimo returned no data for query: {query.strip()[:40]}...{reason}")
            return result
        raise RuntimeError(f"Podimo rate limited after 5 attempts: {query.strip()[:40]}...")

    async def authorizedPost(self, query, variables):
        """post() with the account token; if Podimo rejects the token, log in again and retry once."""
        try:
            return await self.post(self.generateHeaders(self.token), query, variables)
        except Unauthorized as exc:
            if self.logins >= MAX_LOGINS:
                raise
            logging.warning(f"Podimo rejected the token, logging in again: {exc}")
            await self.podimoLogin()
            return await self.post(self.generateHeaders(self.token), query, variables)

    async def podimoLogin(self):
        self.logins += 1
        headers = self.generateHeaders(None)
        query = """
            query AuthorizationAuthorize($email: String!, $password: String!, $locale: String!) {
                tokenWithCredentials(
                    email: $email
                    password: $password
                    locale: $locale
                ) {
                    token
                }
            }
        """
        variables = {
            "email": self.username,
            "password": self.password,
            "locale": self.locale,
        }
        result = await self.post(headers, query, variables)
        token_data = result.get("tokenWithCredentials")
        if not token_data:
            raise ValueError("Invalid Podimo credentials — did not receive tokenWithCredentials")
        if not token_data["token"]:
            raise ValueError("Invalid Podimo credentials — did not receive token")
        self.token = token_data["token"]
        if self.on_login:
            self.on_login(self.token)
        return self.token

    async def getPodcasts(self, podcast_id: str, limit: int = None):
        query = """
            query ChannelEpisodesQuery($podcastId: String!, $limit: Int!, $offset: Int!, $sorting: PodcastEpisodeSorting) {
                episodes: podcastEpisodes(
                    podcastId: $podcastId
                    converted: true
                    published: true
                    limit: $limit
                    offset: $offset
                    sorting: $sorting
                ) {
                    ...EpisodeBase
                }
                podcast: podcastById(podcastId: $podcastId) {
                    title
                    description
                    authorName
                    language
                    images {
                        coverImageUrl
                    }
                }
            }

            fragment EpisodeBase on PodcastEpisode {
                id
                artist
                podcastName
                imageUrl
                description
                datetime
                publishDatetime
                title
                audio {
                    url
                    duration
                }
                streamMedia {
                    duration
                    url
                }
            }
        """
        page_size = 100
        offset = 0
        full_result = None

        while True:
            variables = {
                "podcastId": podcast_id,
                "limit": page_size,
                "offset": offset,
                "sorting": "PUBLISHED_DESCENDING",
            }
            result = await self.authorizedPost(query, variables)
            if full_result is None:
                full_result = result
            else:
                full_result["episodes"] += result["episodes"]
            fetched = len(result["episodes"])
            logging.debug(f"Fetched {fetched} episodes at offset {offset}")
            if fetched < page_size:
                break
            offset += page_size

        if limit is not None:
            full_result["episodes"] = full_result["episodes"][:limit]

        return full_result
