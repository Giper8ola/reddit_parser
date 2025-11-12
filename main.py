import os
import threading
import requests
import re
import time
import random
import logging
from typing import List, Dict, Optional, Any
from pathlib import Path
from collections import deque

from dotenv import load_dotenv

from PIL import Image
from flask import Flask, jsonify
from waitress import serve

load_dotenv('.env')


class Settings:
    TARGET_CACHE_SIZE: int = 5
    AVATAR_FOLDER: Path = Path("./avatars")
    FINAL_IMAGE_SIZE: int = 500

    REDDIT_CLIENT_ID: Optional[str] = os.getenv("REDDIT_CLIENT_ID")
    REDDIT_CLIENT_SECRET: Optional[str] = os.getenv("REDDIT_CLIENT_SECRET")

    IMAGEBAN_API_TOKEN: Optional[str] = os.getenv("IMAGEBAN_API_TOKEN")

    REDDIT_USER_AGENT: str = "HypeSniperFetcher/1.0"
    POSTS_PER_SUBREDDIT: int = 75
    CLICKBAIT_SUBREDDITS: List[str] = ['UpvoteBecauseGirl', 'prettygirls', 'gentlemanboners', 'Hololive', 'awwnime']
    MEME_SUBREDDITS: List[str] = ['PoliticalHumor', 'cryptomemes']
    MIN_UPVOTE_RATIO: float = 0.85
    MIN_UPVOTE_SCORE: int = 50
    TITLE_BLACKLIST: List[str] = [
        'chart', 'analysis', 'price', 'technical', 'ta', 'graph', 'tradingview', 'portfolio', 'discussion',
        'question', 'advice', 'help', 'giveaway', 'dd', 'info', 'meme', 'comic', 'template', 'panel',
        'when you', 'tfw', 'hello from', 'daily', 'oc', 'edit'
    ]
    FLAIR_BLACKLIST: List[str] = ['meme', 'shitpost', 'comic', 'template', 'video', 'clip', 'fanfic']


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(threadName)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

try:
    import praw
except ImportError:
    logger.critical("ОШИБКА: Библиотека 'praw' не установлена. Выполните: pip install praw")
    exit()


class MemeFetcher:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.reddit = self._connect_to_reddit()
        self.cache: deque = deque()
        self.lock = threading.Lock()
        self.refill_event = threading.Event()
        self.processed_post_ids: set = set()

    def _connect_to_reddit(self) -> Optional[praw.Reddit]:
        if not all([self.settings.REDDIT_CLIENT_ID, self.settings.REDDIT_CLIENT_SECRET]):
            logger.critical("КРИТИЧЕСКАЯ ОШИБКА: Учетные данные Reddit не найдены в .env файле.")
            return None
        try:
            reddit_instance = praw.Reddit(
                client_id=self.settings.REDDIT_CLIENT_ID,
                client_secret=self.settings.REDDIT_CLIENT_SECRET,
                user_agent=self.settings.REDDIT_USER_AGENT,
                read_only=True
            )
            reddit_instance.user.me()
            logger.info("Успешно подключен к Reddit API.")
            return reddit_instance
        except Exception as e:
            logger.critical(f"КРИТИЧЕСКАЯ ОШИБКА: Не удалось подключиться к Reddit API: {e}")
            return None

    def _upload_to_imageban(self, filepath: Path) -> Optional[str]:
        if not self.settings.IMAGEBAN_API_TOKEN:
            logger.error("Токен IMAGEBAN_API_TOKEN не найден в .env файле. Загрузка невозможна.")
            return None

        api_url = "https://api.imageban.ru/v1"
        headers = {"Authorization": f"Bearer {self.settings.IMAGEBAN_API_TOKEN}"}

        try:
            with open(filepath, "rb") as f:
                files = {"image": f}
                response = requests.post(api_url, headers=headers, files=files, timeout=30)
                response.raise_for_status()

            data = response.json()

            if data.get("success"):
                image_url = data.get("data", {}).get("link")
                if image_url:
                    logger.info(f"Изображение успешно загружено на Imageban: {image_url}")
                    return image_url
                else:
                    logger.warning("Imageban API вернул успех, но URL не найден в ответе.")
                    return None
            else:
                error_msg = data.get("error", {}).get("message", "Неизвестная ошибка")
                logger.warning(f"Ошибка загрузки на Imageban: {error_msg}")
                return None
        except requests.RequestException as e:
            logger.error(f"Сетевая ошибка при загрузке на Imageban: {e}")
            return None
        except (IOError, Exception) as e:
            logger.error(f"Ошибка файла или JSON при работе с Imageban: {e}")
            return None

    def _process_post(self, post) -> Optional[Dict[str, Any]]:
        coin_name = self._clean_and_generate_name(post.title)
        if not coin_name or len(coin_name) < 4:
            return None

        logger.info(f"    -> Кандидат: '{coin_name}' из r/{post.subreddit.display_name}")

        temp_filepath = self.settings.AVATAR_FOLDER / f"temp_{post.name}.jpg"
        final_filepath = self.settings.AVATAR_FOLDER / f"{coin_name}.jpg"

        try:
            if not self._download_image(post.url, temp_filepath): return None
            if not self._process_image_to_square(temp_filepath, final_filepath): return None

            image_url = self._upload_to_imageban(final_filepath)

            if not image_url:
                return None

            ticker = self._generate_ticker(coin_name)
            return {
                "post_id": post.name,
                "name": coin_name,
                "ticker": ticker,
                "avatar_path": image_url
            }
        finally:
            if temp_filepath.exists(): temp_filepath.unlink()
            if final_filepath.exists(): final_filepath.unlink()

    def get_meme_from_cache(self) -> Optional[Dict[str, Any]]:
        meme_to_serve = None
        with self.lock:
            if not self.cache:
                return None
            meme_to_serve = self.cache.popleft()

        self.refill_event.set()

        if meme_to_serve:
            logger.info(f"[API] Выдан контент: {meme_to_serve['name']}. В кэше осталось: {len(self.cache)}")

        return meme_to_serve

    def _is_post_valid(self, post) -> bool:
        if not post.url.lower().endswith(('.jpg', '.jpeg', '.png')): return False
        if post.stickied or post.over_18: return False
        if post.name in self.processed_post_ids: return False
        title_lower = post.title.lower()
        if any(word in title_lower for word in self.settings.TITLE_BLACKLIST): return False
        if post.link_flair_text and any(
                word in post.link_flair_text.lower() for word in self.settings.FLAIR_BLACKLIST): return False
        if post.upvote_ratio < self.settings.MIN_UPVOTE_RATIO or post.score < self.settings.MIN_UPVOTE_SCORE:
            return False
        return True

    def search_and_process(self) -> bool:
        search_strategies = [
            {'sort': 'rising', 'time': None, 'name': 'Взлетающие'},
            {'sort': 'hot', 'time': None, 'name': 'Горячее'},
            {'sort': 'top', 'time': 'hour', 'name': 'Лучшее за час'}
        ]

        for strategy in search_strategies:
            logger.info(f"Попытка: стратегия '{strategy['name']}'...")
            search_groups = [("Кликбейт", self.settings.CLICKBAIT_SUBREDDITS), ("Мемы", self.settings.MEME_SUBREDDITS)]
            random.shuffle(search_groups)

            for group_type, sub_list in search_groups:
                logger.info(f"    -> Поиск в группе '{group_type}'...")
                random.shuffle(sub_list)
                for subreddit_name in sub_list:
                    try:
                        subreddit = self.reddit.subreddit(subreddit_name)
                        gen_method = getattr(subreddit, strategy['sort'])

                        posts_generator = gen_method(
                            limit=self.settings.POSTS_PER_SUBREDDIT,
                            time_filter=strategy['time']
                        ) if strategy['time'] else gen_method(limit=self.settings.POSTS_PER_SUBREDDIT)

                        for post in posts_generator:
                            if self._is_post_valid(post):
                                new_entry = self._process_post(post)
                                if new_entry:
                                    self._add_to_cache(new_entry)
                                    return True
                    except Exception as e:
                        logger.warning(f"Ошибка при обработке r/{subreddit_name}: {e}")
        return False

    def _add_to_cache(self, new_entry: Dict[str, Any]):
        with self.lock:
            self.cache.append(new_entry)
            self.processed_post_ids.add(new_entry['post_id'])
            logger.info(f"✅ УСПЕХ! Контент '{new_entry['name']}' добавлен в кэш. Размер кэша: {len(self.cache)}")

    def run(self):
        if not self.reddit: return
        logger.info("Снайпер-охотник за хайпом запущен.")
        while True:
            is_full = False
            with self.lock:
                if len(self.cache) >= self.settings.TARGET_CACHE_SIZE:
                    is_full = True

            if is_full:
                self.refill_event.clear()
                logger.info(
                    f"Кэш полон ({len(self.cache)}/{self.settings.TARGET_CACHE_SIZE}). Снайпер в режиме ожидания...")
                self.refill_event.wait()
                continue

            current_cache_size = len(self.cache)
            logger.info(f"В кэше {current_cache_size}/{self.settings.TARGET_CACHE_SIZE}. Начинаю охоту...")
            if not self.search_and_process():
                logger.info("Не удалось найти новый контент. Пауза 60 секунд.")
                time.sleep(60)

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "status": "running",
                "cache_size": len(self.cache),
                "target_cache_size": self.settings.TARGET_CACHE_SIZE,
                "cached_names": [m['name'] for m in self.cache]
            }

    @staticmethod
    def _clean_and_generate_name(title: str) -> Optional[str]:
        cleaned_title = re.sub(r'[^a-zA-Z\s]', '', title)
        words = cleaned_title.lower().split()
        stop_words = {'a', 'an', 'the', 'my', 'is', 'in', 'it', 'when', 'for', 'of', 'i', 'me', 'to', 'this'}
        filtered_words = [word for word in words if word not in stop_words and len(word) > 2]
        if not filtered_words: return None
        coin_name = "".join(word.capitalize() for word in filtered_words[:4])
        return coin_name[:30]

    @staticmethod
    def _generate_ticker(coin_name: str) -> str:
        return f"${''.join([word[0] for word in re.findall('[A-Z][^A-Z]*', coin_name)]).upper()}"[:5]

    def _download_image(self, url: str, filepath: Path) -> bool:
        try:
            response = requests.get(url, stream=True, timeout=15)
            response.raise_for_status()
            with open(filepath, 'wb') as f:
                f.write(response.content)
            return True
        except requests.RequestException as e:
            logger.warning(f"Ошибка скачивания {url}: {e}")
            return False

    def _process_image_to_square(self, input_path: Path, output_path: Path) -> bool:
        try:
            with Image.open(input_path) as img:
                if img.width == 0 or img.height == 0: return False
                new_size = min(img.size)
                left, top = (img.width - new_size) / 2, (img.height - new_size) / 2
                img_cropped = img.crop((left, top, left + new_size, top + new_size))
                img_resized = img_cropped.resize((self.settings.FINAL_IMAGE_SIZE, self.settings.FINAL_IMAGE_SIZE),
                                                 Image.Resampling.LANCZOS)
                if img_resized.mode != 'RGB': img_resized = img_resized.convert('RGB')
                img_resized.save(output_path, "JPEG", quality=90)
            return True
        except Exception as e:
            logger.warning(f"Ошибка обработки изображения {input_path}: {e}")
            return False

def purge_all_data(settings: Settings):
    logger.info("Запуск полной очистки старых данных...")
    if settings.AVATAR_FOLDER.exists():
        for f in settings.AVATAR_FOLDER.iterdir():
            if f.is_file():
                try:
                    f.unlink()
                except OSError as e:
                    logger.error(f"Не удалось удалить файл {f}: {e}")
    logger.info("Полная очистка завершена.")


app = Flask(__name__)
settings = Settings()
fetcher = MemeFetcher(settings)


@app.route('/get_meme', methods=['GET'])
def get_meme():
    meme_to_serve = fetcher.get_meme_from_cache()
    if not meme_to_serve:
        return jsonify({"error": "Кэш пуст, ожидается пополнение..."}), 503
    return jsonify(meme_to_serve)


@app.route('/status', methods=['GET'])
def get_status():
    return jsonify(fetcher.get_status())


if __name__ == '__main__':
    settings.AVATAR_FOLDER.mkdir(exist_ok=True)
    purge_all_data(settings)

    fetcher_thread = threading.Thread(target=fetcher.run, name="MemeFetcherThread", daemon=True)
    fetcher_thread.start()

    logger.info("Запуск API сервера на http://127.0.0.1:5000")
    serve(app, host='0.0.0.0', port=5000)