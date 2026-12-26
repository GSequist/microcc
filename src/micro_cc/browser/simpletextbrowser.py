from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import unquote, unquote_plus, urljoin, urlparse
from micro_cc.browser._md_convert import (
    FileConversionException,
    MarkdownConverter,
    UnsupportedFormatException,
)
from bs4 import BeautifulSoup
from micro_cc.browser._cookies import COOKIES
import pathvalidate
import requests
import mimetypes
import os
import pathlib
import re
import time
import uuid


class SimpleTextBrowser:
    """(In preview) An extremely simple text-based web browser comparable to Lynx. Suitable for Agentic use."""

    def __init__(
        self,
        start_page: Optional[str] = None,
        viewport_size: Optional[int] = 1024 * 8,
        downloads_folder: Optional[Union[str, None]] = None,
        request_kwargs: Optional[Union[Dict[str, Any], None]] = None,
        project_dir: Optional[str] = None,
    ):
        self.start_page: str = start_page if start_page else "about:blank"
        self.viewport_size = viewport_size
        self.downloads_folder = downloads_folder
        self.history: List[Tuple[str, float]] = list()
        self.page_title: Optional[str] = None
        self.viewport_current_page = 0
        self.viewport_pages: List[Tuple[int, int]] = list()
        self.set_address(self.start_page)
        self.request_kwargs = request_kwargs
        self.request_kwargs["cookies"] = COOKIES
        self._mdconvert = MarkdownConverter()
        self._page_content: str = ""
        self.project_dir = project_dir
        self._find_on_page_query: Union[str, None] = None
        self._find_on_page_last_result: Union[int, None] = (
            None  # Location of the last result
        )

    @property
    def address(self) -> str:
        """Return the address of the current page."""
        return self.history[-1][0]

    def set_address(self, uri_or_path: str, filter_year: Optional[int] = None) -> None:
        # TODO: Handle anchors
        self.history.append((uri_or_path, time.time()))

        if uri_or_path == "about:blank":
            self._set_page_content("")
        elif uri_or_path.startswith("google:"):
            self._search(
                uri_or_path[len("google:") :].strip(), filter_year=filter_year
            )
        else:
            if (
                not uri_or_path.startswith("http:")
                and not uri_or_path.startswith("https:")
                and not uri_or_path.startswith("file:")
            ):
                if len(self.history) > 1:
                    prior_address = self.history[-2][0]
                    uri_or_path = urljoin(prior_address, uri_or_path)
                    self.history[-1] = (uri_or_path, self.history[-1][1])
            self._fetch_page(uri_or_path)

        self.viewport_current_page = 0
        self.find_on_page_query = None
        self.find_on_page_viewport = None

    @property
    def viewport(self) -> str:
        """Return the content of the current viewport."""
        bounds = self.viewport_pages[self.viewport_current_page]
        return self.page_content[bounds[0] : bounds[1]]

    @property
    def page_content(self) -> str:
        """Return the full contents of the current page."""
        return self._page_content

    def _set_page_content(self, content: str) -> None:
        """Sets the text content of the current page."""
        self._page_content = content
        self._split_pages()
        if self.viewport_current_page >= len(self.viewport_pages):
            self.viewport_current_page = len(self.viewport_pages) - 1

    def page_down(self) -> None:
        self.viewport_current_page = min(
            self.viewport_current_page + 1, len(self.viewport_pages) - 1
        )

    def page_up(self) -> None:
        self.viewport_current_page = max(self.viewport_current_page - 1, 0)

    def find_on_page(self, query: str) -> Union[str, None]:
        """Searches for the query from the current viewport forward, looping back to the start if necessary."""

        # Same query as the last search: continue from its position via find_next.
        if (
            query == self._find_on_page_query
            and self.viewport_current_page == self._find_on_page_last_result
        ):
            return self.find_next()

        self._find_on_page_query = query
        viewport_match = self._find_next_viewport(query, self.viewport_current_page)
        if viewport_match is None:
            self._find_on_page_last_result = None
            return None
        else:
            self.viewport_current_page = viewport_match
            self._find_on_page_last_result = viewport_match
            return self.viewport

    def find_next(self) -> Union[str, None]:
        """Scroll to the next viewport that matches the query"""

        if self._find_on_page_query is None:
            return None

        starting_viewport = self._find_on_page_last_result
        if starting_viewport is None:
            starting_viewport = 0
        else:
            starting_viewport += 1
            if starting_viewport >= len(self.viewport_pages):
                starting_viewport = 0

        viewport_match = self._find_next_viewport(
            self._find_on_page_query, starting_viewport
        )
        if viewport_match is None:
            self._find_on_page_last_result = None
            return None
        else:
            self.viewport_current_page = viewport_match
            self._find_on_page_last_result = viewport_match
            return self.viewport

    def _find_next_viewport(
        self, query: str, starting_viewport: int
    ) -> Union[int, None]:
        """Search for matches between the starting viewport looping when reaching the end."""

        if query is None:
            return None

        nquery = re.sub(r"\*", "__STAR__", query)
        nquery = " " + (" ".join(re.split(r"\W+", nquery))).strip() + " "
        nquery = nquery.replace(
            " __STAR__ ", "__STAR__ "
        )  # Merge isolated stars with prior word
        nquery = nquery.replace("__STAR__", ".*").lower()

        if nquery.strip() == "":
            return None

        idxs = list()
        idxs.extend(range(starting_viewport, len(self.viewport_pages)))
        idxs.extend(range(0, starting_viewport))

        for i in idxs:
            bounds = self.viewport_pages[i]
            content = self.page_content[bounds[0] : bounds[1]]

            # TODO: Remove markdown links and images
            ncontent = " " + (" ".join(re.split(r"\W+", content))).strip().lower() + " "
            if re.search(nquery, ncontent):
                return i

        return None

    def visit_page(self, path_or_uri: str, filter_year: Optional[int] = None) -> str:
        """Update the address, visit the page, and return the content of the viewport."""
        self.set_address(path_or_uri, filter_year=filter_year)
        return self.viewport

    def _split_pages(self) -> None:
        # Do not split search results
        if self.address.startswith("google:"):
            self.viewport_pages = [(0, len(self._page_content))]
            return

        if len(self._page_content) == 0:
            self.viewport_pages = [(0, 0)]
            return

        self.viewport_pages = []
        start_idx = 0
        while start_idx < len(self._page_content):
            end_idx = min(start_idx + self.viewport_size, len(self._page_content))  # type: ignore[operator]
            # Adjust to end on a space
            while end_idx < len(self._page_content) and self._page_content[
                end_idx - 1
            ] not in [" ", "\t", "\r", "\n"]:
                end_idx += 1
            self.viewport_pages.append((start_idx, end_idx))
            start_idx = end_idx

    def _search(self, query: str, filter_year: Optional[int] = None) -> None:
        """SerpAPI if SERPAPI_KEY is set, else keyless Yahoo (Bing-powered) results page."""
        self.page_title = f"{query} - Search"
        results: List[Dict[str, str]] = []  # title, link, snippet, date, source

        serpapi_key = os.getenv("SERPAPI_KEY")  # read per call so /login takes effect immediately
        if serpapi_key:
            from serpapi import GoogleSearch

            params = {"engine": "google", "q": query, "api_key": serpapi_key}
            if filter_year is not None:
                params["tbs"] = (
                    f"cdr:1,cd_min:01/01/{filter_year},cd_max:12/31/{filter_year}"
                )
            search = GoogleSearch(params)
            if os.getenv("MICROCC_KEY_PROXY"):  # under cron the key is a stand-in
                search.BACKEND = f"{os.environ['MICROCC_KEY_PROXY']}/serpapi"
            for r in search.get_dict().get("organic_results", []):
                results.append(
                    {
                        "title": r["title"],
                        "link": r["link"],
                        "snippet": r.get("snippet", ""),
                        "date": r.get("date", ""),
                        "source": r.get("source", ""),
                    }
                )
        else:
            # Keyless fallback: Yahoo's results page (Bing-powered); it 500s transiently, so retry.
            kwargs = (self.request_kwargs or {}).copy()
            kwargs.pop("cookies", None)  # site cookies don't belong on search requests
            kwargs["headers"] = {**kwargs.get("headers", {}), "Accept-Language": "en-US,en;q=0.9"}
            soup, status = None, None
            for attempt in range(3):
                res = requests.get("https://search.yahoo.com/search", params={"p": query}, **kwargs)
                status = res.status_code
                if status == 200:
                    soup = BeautifulSoup(res.text, "html.parser")
                    if soup.select("div.relsrch"):
                        break
                time.sleep(1 + attempt)
            if soup is None:
                raise Exception(
                    f"Web search unavailable (HTTP {status}). Retry later, or set a SERPAPI_KEY via /login -> Web search."
                )
            for d in soup.select("div.relsrch"):
                a = d.select_one("div[class*=Title] a")
                if a is None:
                    continue
                link = a["href"]
                if "/RU=" in link:  # Yahoo wraps links: .../RU=<url-encoded target>/RK=...
                    link = unquote_plus(link.split("/RU=", 1)[1].split("/RK=", 1)[0].split("/RS=", 1)[0])
                h = d.select_one("div[class*=Title] h3")
                p = d.select_one("div[class*=Text]")
                results.append(
                    {
                        "title": (h or a).get_text(" ", strip=True),
                        "link": link,
                        "snippet": p.get_text(" ", strip=True) if p else "",
                        "date": "",
                        "source": "",
                    }
                )

        if not results:
            year_filter_message = (
                f" with filter year={filter_year}"
                if filter_year is not None and serpapi_key
                else ""
            )
            self._set_page_content(
                f"No results found for '{query}'{year_filter_message}. Try with a more general query, or remove the year filter."
            )
            return

        def _prev_visit(url):
            for i in range(len(self.history) - 1, -1, -1):
                if self.history[i][0] == url:
                    return f"You previously visited this page {round(time.time() - self.history[i][1])} seconds ago.\n"
            return ""

        web_snippets: List[str] = []
        for idx, r in enumerate(results, 1):
            date = f"\nDate published: {r['date']}" if r["date"] else ""
            source = f"\nSource: {r['source']}" if r["source"] else ""
            snippet = f"\n{r['snippet']}" if r["snippet"] else ""
            web_snippets.append(
                f"{idx}. [{r['title']}]({r['link']}){date}{source}\n{_prev_visit(r['link'])}{snippet}"
            )

        self._set_page_content(
            f"A web search for '{query}' found {len(web_snippets)} results:\n\n## Web Results\n"
            + "\n\n".join(web_snippets)
        )

    def _fetch_page(self, url: str) -> None:
        download_path = ""
        try:
            if url.startswith("file://"):
                download_path = os.path.normcase(os.path.normpath(unquote(url[7:])))
                res = self._mdconvert.convert_local(download_path)
                self.page_title = res.title
                self._set_page_content(res.text_content)
            else:
                request_kwargs = (
                    self.request_kwargs.copy()
                    if self.request_kwargs is not None
                    else {}
                )
                request_kwargs["stream"] = True

                response = requests.get(url, **request_kwargs)
                response.raise_for_status()

                content_type = response.headers.get("content-type", "")

                if "text/" in content_type.lower():
                    res = self._mdconvert.convert_response(response)
                    self.page_title = res.title
                    self._set_page_content(res.text_content)
                else:
                    fname = None
                    download_path = None
                    try:
                        fname = pathvalidate.sanitize_filename(
                            os.path.basename(urlparse(url).path)
                        ).strip()
                        download_path = os.path.abspath(
                            os.path.join(self.downloads_folder, fname)
                        )

                        suffix = 0
                        while os.path.exists(download_path) and suffix < 1000:
                            suffix += 1
                            base, ext = os.path.splitext(fname)
                            new_fname = f"{base}__{suffix}{ext}"
                            download_path = os.path.abspath(
                                os.path.join(self.downloads_folder, new_fname)
                            )

                    except NameError:
                        pass

                    if fname is None:
                        extension = mimetypes.guess_extension(content_type)
                        if extension is None:
                            extension = ".download"
                        fname = str(uuid.uuid4()) + extension
                        download_path = os.path.abspath(
                            os.path.join(self.downloads_folder, fname)
                        )

                    with open(download_path, "wb") as fh:
                        for chunk in response.iter_content(chunk_size=512):
                            fh.write(chunk)

                    # Render before the file is removed below.
                    local_uri = pathlib.Path(download_path).as_uri()
                    self.set_address(local_uri)

                    # Temp download; removed once rendered.
                    try:
                        os.remove(download_path)
                    except Exception as e:
                        print(f"Failed to cleanup temporary file: {e}")

        except UnsupportedFormatException as e:
            print(e)
            try:
                if os.path.exists(download_path):
                    os.remove(download_path)
            except:
                pass
            self.page_title = "Unsupported Format"
            self._set_page_content(
                f"## Unsupported Format\n\nCannot convert this file type: {str(e)}"
            )
        except FileConversionException as e:
            print(e)
            try:
                if os.path.exists(download_path):
                    os.remove(download_path)
            except:
                pass
            self.page_title = "Conversion Failed"
            self._set_page_content(
                f"## Conversion Failed\n\nFailed to convert file: {str(e)}"
            )
        except FileNotFoundError:
            try:
                if os.path.exists(download_path):
                    os.remove(download_path)
            except:
                pass
            self.page_title = "Error 404"
            self._set_page_content(f"## Error 404\n\nFile not found")
        except requests.exceptions.RequestException as request_exception:
            try:
                if os.path.exists(download_path):
                    os.remove(download_path)
            except:
                pass

            try:
                self.page_title = f"Error {response.status_code}"
                content_type = response.headers.get("content-type", "")
                if content_type is not None and "text/html" in content_type.lower():
                    res = self._mdconvert.convert(response)
                    self.page_title = f"Error {response.status_code}"
                    self._set_page_content(
                        f"## Error {response.status_code}\n\n{res.text_content}"
                    )
                else:
                    text = ""
                    for chunk in response.iter_content(
                        chunk_size=512, decode_unicode=True
                    ):
                        text += chunk
                    self.page_title = f"Error {response.status_code}"
                    self._set_page_content(f"## Error {response.status_code}\n\n{text}")
            except NameError:
                self.page_title = "Error"
                self._set_page_content(f"## Error\n\n{str(request_exception)}")

    def _state(self) -> Tuple[str, str]:
        header = f"Address: {self.address}\n"
        if self.page_title is not None:
            header += f"Title: {self.page_title}\n"

        current_page = self.viewport_current_page
        total_pages = len(self.viewport_pages)

        address = self.address
        for i in range(len(self.history) - 2, -1, -1):
            if self.history[i][0] == address:
                header += f"You previously visited this page {round(time.time() - self.history[i][1])} seconds ago.\n"
                break

        header += (
            f"Viewport position: Showing page {current_page + 1} of {total_pages}.\n"
        )
        return (header, self.viewport)
