# Библиотеки: 1.Метод векторизации из ML(перевод слов в векторы) 2.Метод косинусного сходства
# (измеряет угол между векторами: чем ближе к 1, тем выше схожесть)
from typing import Dict, List, Optional, Tuple, Any

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

# Порог, ниже чего название считается не относящимся к запросу
MIN_SIMILARITY = 0.30
# Насколько накопленный спрос сдвигает порядок выдачи. Порог прохождения он не меняет:
# товар, который никто не выбирал, не вылезет по одному только весу
DEMAND_BOOST = 0.15

class AISearch:
    # Переводим слова в матрицы(оптимальные значения для русского языка)
    # char_wb - режем слово на куски(n-граммы), ngram_range = (2, 4) - нарезка от двух до 4 букв
    def __init__(self):
        self.vectorizer = TfidfVectorizer(analyzer='char_wb', ngram_range=(2, 4))

    # Поиск совпадений: 1.Слова от пользователя - str. 2. Список кортежей из БД
    # (product_code, sku_id, title, url). 3.Количество совпадений - int
    # Строки считаются процессорозависимыми, поэтому вызывается из рабочего потока бота
    def find_best_matches(self, user_query: str, db_products: List[Tuple[Any, ...]],
                          limit: int = 3, demand: Optional[Dict[str, float]] = None) -> List[Tuple[Any, ...]]:
        # Защита от пустого сообщения или пустой базы
        if not db_products or not user_query.strip():
            return []
        # Обучение идёт только по текстовым названиям
        product_titles = [prod[2] for prod in db_products]
        # Берем все названия, разбиваем их на части(2,3,4) и обучаемся - fit
        # Преобразуем слова в векторы - transform
        tfidf_matrix = self.vectorizer.fit_transform(product_titles)
        # Запрос пользователя тоже в векторы
        query_vector = self.vectorizer.transform([user_query])
        # Ищем процент совпадения с помощью косинуса угла векторов
        similarity_scores = cosine_similarity(query_vector, tfidf_matrix).flatten()
        # Все у кого совпадение выше порога собираем в список
        scored_products = [
            (score, db_products[index])
            for index, score in enumerate(similarity_scores)
            if score > MIN_SIMILARITY
        ]
        if demand:
            # Порядок правим спросом: то, что уже выбирали по этому запросу, идёт выше
            scored_products = [
                (score + DEMAND_BOOST * demand.get(str(prod[0]), 0.0), prod)
                for score, prod in scored_products
            ]
        # Сортируем по убыванию и берем топ
        scored_products.sort(key=lambda item: item[0], reverse=True)
        return [prod_data for score, prod_data in scored_products[:limit]]
