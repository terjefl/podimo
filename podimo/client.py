import asyncio
import logging

from podimo.utils import randomFlyerId, generateHeaders as gHdrs, async_wrap

GRAPHQL_URL = "https://podimo.com/graphql"


class PodimoClient:
    def __init__(self, username: str, password: str, region: str, locale: str):
        self.username = username
        self.password = password
        self.region = region
        self.locale = locale
        self.token = None
        self.scraper = None

    def generateHeaders(self, authorization):
        return gHdrs(authorization, self.locale)

    def errorSummary(self, errors) -> str:
        """The GraphQL error messages as " (a; b)", or "". Ends up on the public /status, so no email."""
        if not isinstance(errors, list):
            return ""
        messages = [str(e["message"]) for e in errors if isinstance(e, dict) and e.get("message")]
        summary = " ".join("; ".join(messages).split())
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
                raise RuntimeError(f"Podimo returned no data for query: {query.strip()[:40]}...{reason}")
            return result
        raise RuntimeError(f"Podimo rate limited after 5 attempts: {query.strip()[:40]}...")

    async def getPreregisterToken(self):
        headers = self.generateHeaders(None)
        query = """
            query AuthorizationPreregisterUser($locale: String!, $countryCode: String, $appsFlyerId: String) {
                tokenWithPreregisterUser(
                    locale: $locale
                    countryCode: $countryCode
                    source: MOBILE
                    appsFlyerId: $appsFlyerId
                    currentCountry: $countryCode
                ) {
                    token
                }
            }
        """
        variables = {"locale": self.locale, "countryCode": self.region, "appsFlyerId": randomFlyerId()}
        result = await self.post(headers, query, variables)
        self.preauth_token = result["tokenWithPreregisterUser"]["token"]
        if not self.preauth_token:
            raise RuntimeError("Podimo did not provide a preauth token")
        return self.preauth_token

    async def getOnboardingId(self):
        headers = self.generateHeaders(self.preauth_token)
        query = """
            query OnboardingQuery {
                userOnboardingFlow {
                    id
                }
            }
        """
        variables = {"locale": self.locale, "countryCode": self.region}
        result = await self.post(headers, query, variables)
        self.prereg_id = result["userOnboardingFlow"]["id"]
        return self.prereg_id

    async def podimoLogin(self):
        await self.getPreregisterToken()
        await self.getOnboardingId()
        headers = self.generateHeaders(self.preauth_token)
        query = """
            query AuthorizationAuthorize($email: String!, $password: String!, $locale: String!, $preregisterId: String) {
                tokenWithCredentials(
                    email: $email
                    password: $password
                    locale: $locale
                    preregisterId: $preregisterId
                ) {
                    token
                }
            }
        """
        variables = {
            "email": self.username,
            "password": self.password,
            "locale": self.locale,
            "preregisterId": self.prereg_id,
        }
        result = await self.post(headers, query, variables)
        token_data = result.get("tokenWithCredentials")
        if not token_data:
            raise ValueError("Invalid Podimo credentials — did not receive tokenWithCredentials")
        self.token = token_data["token"]
        if not self.token:
            raise ValueError("Invalid Podimo credentials — did not receive token")
        return self.token

    async def getPodcasts(self, podcast_id: str, limit: int = None):
        headers = self.generateHeaders(self.token)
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
            result = await self.post(headers, query, variables)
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
