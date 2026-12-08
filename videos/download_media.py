"""Run yt-dlp with an AAC preference limited to its chosen audio language."""

from yt_dlp import YoutubeDL, parse_options
from yt_dlp.utils import DownloadError


AAC_CODECS = {"aac", "mp4a.40.2", "mp4a.40.5", "mp4a.40.29"}


class MediaDownloader(YoutubeDL):
    def build_format_selector(self, format_spec):
        select = super().build_format_selector(format_spec)

        def prefer_aac(context):
            for choice in select(context):
                tracks = choice.get("requested_formats", ())
                if len(tracks) != 2 or tracks[1].get("acodec") in AAC_CODECS:
                    yield choice
                    continue

                video, audio = tracks
                aac_tracks = [
                    track for track in context["formats"]
                    if track.get("vcodec") == "none"
                    and track.get("acodec") in AAC_CODECS
                    and track.get("language") == audio.get("language")
                    and track.get("language_preference") == audio.get("language_preference")
                ]
                if aac_tracks:
                    # Keep yt-dlp's ranking and merge metadata for the chosen pair.
                    choice = next(select({**context, "formats": [video, *aac_tracks]}), choice)
                yield choice

        return prefer_aac


def main() -> int:
    _, _, urls, options = parse_options()
    try:
        with MediaDownloader(options) as downloader:
            return downloader.download(urls)
    except DownloadError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
