# PuffyRAG

> Ask questions about the OpenBSD mailing lists in your own language. PuffyRAG searches a local copy of the archives and cites the messages behind each answer.

PuffyRAG uses retrieval-augmented generation (RAG) to connect questions with discussions between OpenBSD users and developers.

- **[Web interface](#use-the-web-interface)** to ask questions, read replies and explore threads in your browser.
- **Command-line tools** to [search discussions](#search-discussions) or [ask a question](#ask-a-question) from a terminal.
- **Multilingual answers** in the language of your question, subject to model support.
- **Resumable downloads** from Gmane and thread reconstruction from email headers.
- **Hybrid search** combining SQLite FTS5 keywords and EmbeddingGemma vectors.
- **Local answers** from Qwen3 with numbered citations you can check against the original messages.
- **Offline operation** once you have downloaded the software, models and archives.

![PuffyRAG home screen with mailing lists, a question box and search options](docs/puffyrag.png)

## How it works

Suppose a Windows WireGuard client connects to an OpenBSD server but cannot pass traffic. A keyword search can find configuration names, while semantic search can find similar symptoms described in different words. PuffyRAG combines both rankings and sends selected excerpts to a local language model.

Each citation identifies a message by author, date and article number. Open the thread to see what the participants tried, which fix they confirmed and whether their OpenBSD version matches yours.

![PuffyRAG answering a WireGuard question with numbered citations and two source threads](docs/puffyrag-wireguard.png)

PuffyRAG stores messages in `archives/` and indexes in `data/openbsd.sqlite`. It connects to Ollama at `127.0.0.1:11434`. Indexing, searching and answering questions run locally without an API key. You need internet access for initial downloads, new messages and model updates.

## Requirements

- macOS or Linux with Python 3.10 or later and SQLite FTS5. The scripts use only the Python standard library.
- [Ollama](https://ollama.com/download) 0.11.10 or later for semantic search and answer generation. Keyword search and thread browsing work without Ollama.

| Model | Download | Purpose |
|---|---:|---|
| [EmbeddingGemma](https://ollama.com/library/embeddinggemma) | 622 MB | Encodes questions and passages for semantic search. |
| [Qwen3 4B Instruct](https://ollama.com/library/qwen3:4b-instruct) | 2.5 GB | Writes answers from the retrieved excerpts. |

Open the Ollama app. Alternatively, if the service is not already running, start it in a terminal and leave it open. The environment variable below [disables Ollama cloud features](https://docs.ollama.com/faq#how-do-i-disable-ollama-cloud-features).

```sh
OLLAMA_NO_CLOUD=1 ollama serve
```

In another terminal, download the models once and verify that both appear in the list.

```sh
ollama pull embeddinggemma
ollama pull qwen3:4b-instruct
ollama list
```

## Quick start

Run the following commands from the project directory. For a first look, download a small sample from `misc@`, build the indexes and start the web server.

```sh
python3 gmane.py --lists misc --limit 100
python3 ingest.py
python3 threads.py
python3 embed.py
python3 web.py
```

Open [PuffyRAG](http://127.0.0.1:8765/). The sample covers only a small portion of the archive. If you already have an up-to-date index with embeddings, run only `python3 web.py`.

**Upgrading from the French version?** Restart the web server and reload your browser. The SQLite database and embeddings remain compatible. The downloader reads the old `archives/etat.json` checkpoint and saves subsequent progress in `archives/state.json`. Use the English options below in scripts and scheduled jobs. Run any script with `--help` for its full list of options.

## Download messages

`gmane.py` downloads messages over NNTP from Gmane and stores one `.eml` file per article. To collect the full available ranges for two lists, run

```sh
python3 gmane.py --lists misc tech --all
```

Choose from `misc`, `tech`, `announce`, `ports`, `bugs` and `source-changes`. Without `--lists`, the downloader checks all six. Without `--all`, it checks up to 600 article numbers across the selected lists per run by default. Some numbers may be missing.

> **Timing on a MacBook Pro with an Apple M1 Max and 32 GB of memory.** Downloading the `tech@` and `misc@` archives took about **24 hours**, including a 10-second pause after every 100 messages downloaded. Generating embeddings for both lists took approximately **12 hours**. See [Section 1.7, Build the semantic index](#build-the-semantic-index).

Press **Ctrl+C** to stop the download and repeat the command to resume. Use `python3 gmane.py --status` to check progress offline.

## Index messages

`ingest.py` reads the files, cleans the text, deduplicates messages and builds a full-text index.

```sh
python3 ingest.py
python3 ingest.py --search "wireguard"
```

You can index messages while downloads are in progress. Run the import again to pick up new or changed files.

## Build and read threads

Build the thread index, check its status and display a thread from one of its replies.

```sh
python3 threads.py
python3 threads.py --status
python3 threads.py --thread misc 277570 --text
```

The example article numbers require the corresponding messages in your archive. For a small sample, substitute a number from your own search results. The article number is the filename without `.eml` in the output of `ingest.py --search`.

Omit `--text` to show only headers and reply relationships. For example, `#277570 → #277569` means the first message replies to the second.

The `thread_members` table tracks each message's root, parent and depth. PuffyRAG processes each list separately and uses `In-Reply-To` followed by `References`. Matching subjects alone cannot establish a relationship. A missing parent keeps its `Message-ID`.

After downloading more messages, update the index and threads together. Only lists whose relationships may have changed need rebuilding.

```sh
python3 ingest.py && python3 threads.py
```

## Build the semantic index

With Ollama running, generate embeddings for message passages.

```sh
python3 embed.py
```

For a trial, use `python3 embed.py --limit 100` to process at most 100 additional messages. Press **Ctrl+C** to interrupt indexing. Run `python3 embed.py` again to resume from the last committed batch.

```sh
python3 embed.py --status
python3 embed.py --search "Package upgrades fail on -current" --top 3
python3 threads.py --thread misc 284918 --text
```

Semantic search returns the best passage in each matching thread, its cosine similarity score and the article number. Use that number with `threads.py --thread`. A partial index covers only stored passages. The status command works even when Ollama is offline.

The `embeddings` table stores passage offsets and 768-dimensional vectors. Long passages overlap by 120 characters. Changes to a subject or body trigger recalculation. The index tracks model versions to avoid comparing incompatible vectors. Search groups results by thread.

To refresh all indexes after another download, run

```sh
python3 ingest.py && python3 threads.py && python3 embed.py
```

## Search discussions

`search.py` opens the database in read-only mode and returns up to five distinct threads by default.

```sh
python3 search.py "WireGuard on Windows cannot ping OpenBSD" --lists misc --top 3
python3 threads.py --thread misc 277569 --text
```

Hybrid search combines keyword and semantic rankings. A text match covering few query terms carries less weight. The labels `text 2` and `semantic 1` indicate the thread's rank in each search. Each engine may match a different message in the same thread.

If Ollama or the vector index is unavailable, hybrid search displays a warning and falls back to keywords. Keyword search covers all indexed messages even when embeddings are incomplete.

```sh
python3 search.py "pkg_add" --mode text
python3 search.py "Package upgrade failure" --mode semantic
python3 search.py --search "WireGuard Windows" --top 3 --json
```

## Ask a question

With Ollama running, ask a question in your preferred language.

```sh
python3 ask.py "Why can my Windows WireGuard client connect but not ping OpenBSD?"
```

By default, `ask.py` selects excerpts from the top three threads in hybrid search. The model answers in the language of the current question and defaults to English when the language is unclear. Numbers in brackets refer to the sources below the answer.

To ask about one thread without a vector search and then read the original messages, run

```sh
python3 ask.py "Who confirmed the fix?" --thread misc 277569
python3 threads.py --thread misc 277569 --text
```

Use `--lists` to restrict the search, `--top` to consult one to five threads and `--mode` to select `hybrid`, `text` or `semantic`. Even in keyword mode, writing an answer requires a local Ollama model. Select another installed model with `--model`.

```sh
python3 ask.py "Why does pkg_add fail after an upgrade?" --lists misc --top 2
python3 ask.py "Which fix worked?" --thread misc 277569 --json
```

JSON output includes the answer and cited excerpts. Long messages and discussions may be shortened. PuffyRAG checks that each citation points to a supplied excerpt. The model can still misinterpret a message or overlook a version difference. Check the original thread before acting on an answer. PuffyRAG never runs commands found in messages or generated answers.

## Use the web interface

Start the local server from the project directory.

```sh
python3 web.py
```

Open [http://127.0.0.1:8765/](http://127.0.0.1:8765/) and leave the terminal open. Press **Ctrl+C** to stop the server. If the port is busy, run `python3 web.py --port 8080` and open [http://127.0.0.1:8080/](http://127.0.0.1:8080/).

- **New chat** lets you select a mailing list and search mode. Press **Enter** to send or **Shift+Enter** for a new line. You can switch languages between turns. PuffyRAG uses the previous question for context.
- **Sources** opens the thread when you click a citation and highlights the referenced message. Select **Ask about this thread** to limit the next chat to that discussion.
- **Search** returns up to 15 threads without generating an answer. Select a mailing list to see its 25 most recently active threads. **Keywords** and thread browsing work without Ollama.
- **Settings** shows model and index status. You can choose how many threads to consult per answer or clear your chat history.

The server listens only on the local machine and opens SQLite in read-only mode. Your browser stores the last 20 chats for that address and port. The interface requires no additional packages or internet connection.

## Other commands

| Command | Purpose |
|---|---|
| `python3 gmane.py --status` | Check download progress. |
| `python3 ingest.py --status` | View index statistics. |
| `python3 export_mbox.py misc misc.mbox` | Export local messages to a new mbox file independently of indexing. |
| `python3 threads.py --lists misc` | Update threads on `misc@` only. |
| `python3 embed.py --lists tech --batch 8` | Embed `tech@` in batches of eight passages. |
| `python3 -m unittest` | Run the offline test suite. |
