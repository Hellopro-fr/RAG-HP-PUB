import redis
import os
import logging
import hashlib
import json
from collections import Counter

logger = logging.getLogger(__name__)

def _fingerprint(line_key: str) -> str:
    """Short hash of a line: Redis never holds the text of the pages."""
    return hashlib.blake2b(line_key.encode(), digest_size=8).hexdigest()

def _fingerprints(line_keys: set[str]) -> str:
    """All the lines of a page. Two pages with the same lines give the same string."""
    return " ".join(sorted(map(_fingerprint, line_keys)))

class RedisManager:
    """
    Manages atomic batch operations for website pages using a Lua script.
    Guarantees that only one consumer processes a full batch even under high concurrency.
    Also keeps a few reference pages per site, to find the lines its pages repeat (menus, footer...).
    """
    
    MAX_REFERENCE_PAGES = 5
    REFERENCE_PAGES_TTL_SECONDS = 7 * 86400
    
    # Lua script to atomicaly Push, Check Length, and optionally Pop
    LUA_BATCH_SCRIPT = """
    local key = KEYS[1]
    local content = ARGV[1]
    local threshold = tonumber(ARGV[2])
    local ttl = tonumber(ARGV[3])
    
    -- Push the new page content to the list
    redis.call('RPUSH', key, content)
    
    -- Reset expiration on every push to keep the batch alive while active
    redis.call('EXPIRE', key, ttl)
    
    -- Check length
    local len = redis.call('LLEN', key)
    
    if len >= threshold then
        -- Return the batch elements
        local batch = redis.call('LRANGE', key, 0, threshold - 1)
        -- Trim the list (remove processed elements)
        redis.call('LTRIM', key, threshold, -1)
        return batch
    else
        return nil
    end
    """

    # Lua script to atomically add a reference page to a site and return all of them
    LUA_REFERENCE_PAGE_SCRIPT = """
    local pages = cjson.decode(redis.call('GET', KEYS[1]) or '[]')
    
    -- Add the page if there is room and no page has its URL or its lines
    local is_new = #pages < tonumber(ARGV[3])
    for _, page in ipairs(pages) do
        is_new = is_new and page.url ~= ARGV[1] and page.lines ~= ARGV[2]
    end
    if is_new then
        table.insert(pages, {url = ARGV[1], lines = ARGV[2]})
        redis.call('SET', KEYS[1], cjson.encode(pages))
    end
    
    -- Reset expiration on every page to keep the references alive while active
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[4]))
    
    return cjson.encode(pages)
    """

    def __init__(self):
        self.redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379")
        self.client = None
        self.batch_script = None
        self.reference_page_script = None
        
        try:
            self.client = redis.from_url(self.redis_url, decode_responses=True)
            self.batch_script = self.client.register_script(self.LUA_BATCH_SCRIPT)
            self.reference_page_script = self.client.register_script(self.LUA_REFERENCE_PAGE_SCRIPT)
            logger.info(f"✅ Redis Manager connected to {self.redis_url}")
        except Exception as e:
            logger.error(f"❌ Failed to connect to Redis: {e}")

    def buffer_and_check_batch(self, domain: str, page_type: str, payload: str, threshold: int = 3, ttl_seconds: int = 86400):
        """
        Buffers a page payload and checks if the batch is ready.
        
        Args:
            domain (str): The domain name (e.g., 'google.com').
            page_type (str): 'header' or 'footer'.
            payload (str): The serialized JSON message content.
            threshold (int): Number of pages required to trigger processing.
            ttl_seconds (int): Expiration for the buffer key (default 24h).
            
        Returns:
            list[str] | None: Returns list of 3 JSON strings if batch is full, else None.
        """
        if not self.client:
            logger.warning("Redis client not available. Skipping buffering.")
            return None

        # Create a safe key
        # We hash the domain to ensure key safety and consistency
        domain_hash = hashlib.md5(domain.encode()).hexdigest()
        key = f"pending:{page_type}:{domain}:{domain_hash}"
        
        try:
            # Execute atomic Lua script
            result = self.batch_script(keys=[key], args=[payload, threshold, ttl_seconds])
            
            if result:
                logger.info(f"⚡ Batch ready for {domain} ({page_type})! Processing {len(result)} pages.")
                return result
            else:
                logger.info(f"⏳ Page buffered for {domain} ({page_type}). Waiting for more...")
                return None
                
        except redis.RedisError as e:
            logger.error(f"Redis error during batch operation: {e}")
            return None

    def set_reference_pages(self, domain: str, pages: dict[str, set[str]]) -> None:
        """
        Replaces the reference pages of a site.
        
        Args:
            domain (str): The domain name (e.g., 'google.com').
            pages (dict[str, set[str]]): Line keys of each page, by URL. Pages with the same lines count once.
        """
        urls_by_lines = {_fingerprints(line_keys): url for url, line_keys in pages.items()}
        self.client.set(
            f"reference_pages:{domain}",
            json.dumps([{"url": url, "lines": lines} for lines, url in urls_by_lines.items()]),
            ex=self.REFERENCE_PAGES_TTL_SECONDS,
        )

    def find_repeated_lines(self, domain: str, url: str, line_keys: set[str]) -> set[str]:
        """
        Finds the lines of a page seen on at least 2 reference pages of its site. The page becomes
        a reference itself if there is room left and it differs from the others.
        
        Args:
            domain (str): The domain name (e.g., 'google.com').
            url (str): The page URL.
            line_keys (set[str]): The line keys of the page.
            
        Returns:
            set[str]: The repeated ones among line_keys.
        """
        pages = json.loads(self.reference_page_script(
            keys=[f"reference_pages:{domain}"],
            args=[url, _fingerprints(line_keys), self.MAX_REFERENCE_PAGES, self.REFERENCE_PAGES_TTL_SECONDS],
        ))
        sightings = Counter(fingerprint for page in pages for fingerprint in page["lines"].split())
        return {key for key in line_keys if sightings[_fingerprint(key)] >= 2}