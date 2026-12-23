# Running the demo in public

One small Linux server with Docker (2 GB of memory is enough, the model runs elsewhere) and two
domain names that point to it, one for the shop and one for the support service.

1. Get a key for any OpenAI-compatible API, with a **spending limit set at the provider**.
   Without a model the demo still answers, but only with quotes, and it cannot do refunds.
2. On the server:

   ```bash
   git clone https://github.com/SadisticGG/Groundline.git && cd Groundline
   cp .env.example .env
   ```

3. Fill in `.env`. Everything that starts without a value is refused, not guessed.

   ```bash
   SHOP_DOMAIN=shop.example.com
   SUPPORT_DOMAIN=support.example.com
   GROUNDLINE_API_TOKEN=          # openssl rand -hex 32
   SHOP_TOKEN=                    # openssl rand -hex 32, another one
   GROUNDLINE_OPERATOR_PASSWORD=  # for the operator olga
   GROUNDLINE_DAILY_MESSAGES=300  # for all visitors together
   GROUNDLINE_RETENTION_DAYS=7
   ```

   Then the addresses, keys and names of the chat and embedding models.
4. `docker compose -f docker-compose.yml -f deploy/public.yml up -d --build`

Caddy gets the certificates by itself. Only ports 80 and 443 are open; from outside the support
service answers the widget and the console, nothing else.

**Do not publish the operator's password.** An operator reads what every visitor writes and can
answer them. Every guest who signs in to the shop gets a customer and orders of their own.

Update: `git pull`, then the same command. Backup:
`docker compose exec postgres pg_dump -U groundline groundline > backup.sql`.
