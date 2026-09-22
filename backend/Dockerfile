FROM python:3.11-slim

# Вывод не буферизуем: иначе логи появляются пачками и «docker logs -f» молчит
# там, где процесс уже что-то сказал.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Журнал охоты пишется относительно рабочей папки; каталог создаём заранее,
# чтобы том монтировался в готовое место и с правами непривилегированного
# пользователя: пустой именованный том при первом подключении берёт владельца
# у этой папки.
RUN mkdir -p /app/data && useradd --create-home --uid 1000 arbeast \
    && chown -R arbeast:arbeast /app
USER arbeast

# Ревизия, из которой собран образ. Выкладка сверяет её у работающего
# контейнера: 22.09.2026 сборка молча не прошла, и прод перезапустился из
# вчерашнего образа при отчёте об успехе. Стоит в конце, чтобы смена ревизии
# не сбрасывала кэш слоёв с зависимостями.
ARG REVISION=dev
LABEL org.arbeast.revision=$REVISION

EXPOSE 8000

# Без --reload: сторожа TP/SL живут в памяти процесса, и перезапуск снимает
# защиту со всех открытых позиций.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
