{
  config,
  lib,
  pkgs,
  ...
}:

with lib;

let
  cfg = config.services.quant-collectors;

  # Plain CPython env — these collectors only need requests + psycopg2 (the DB is
  # local on this host) plus numpy/pandas for the semi-universe analysis. No
  # nautilus-trader.
  pythonEnv = pkgs.python313.withPackages (ps: [
    ps.requests
    ps.psycopg2
    ps.numpy
    ps.pandas
    ps.pillow
    cfg.ccxtPackage
  ]);

  app = pkgs.runCommand "quant-collectors-app" { } ''
    mkdir -p $out/app
    cp ${./.}/news_collector.py $out/app/news_collector.py
    cp ${./.}/stress_index.py $out/app/stress_index.py
    cp ${./.}/market_collector.py $out/app/market_collector.py
    cp ${./.}/signal_evaluator.py $out/app/signal_evaluator.py
    cp ${./.}/strategy_record.py $out/app/strategy_record.py
    cp ${./.}/alert_dispatcher.py $out/app/alert_dispatcher.py
    cp ${./.}/findata.py $out/app/findata.py
    cp ${./.}/semi_analysis.py $out/app/semi_analysis.py
    cp ${./.}/health_check.py $out/app/health_check.py
    cp ${./.}/dca_boost.py $out/app/dca_boost.py
    cp ${./.}/share_card.py $out/app/share_card.py
    cp ${./.}/market_scan.py $out/app/market_scan.py
    cp ${./.}/ccxt_executor.py $out/app/ccxt_executor.py
    cp ${./.}/htx_notifications.py $out/app/htx_notifications.py
    cp ${./.}/htx_account.py $out/app/htx_account.py
    cp ${./.}/trend_fee_analysis.py $out/app/trend_fee_analysis.py
    cp ${./.}/analyze_trend_fees.py $out/app/analyze_trend_fees.py
    cp ${./.}/bsm.py $out/app/bsm.py
    cp ${./.}/venues.py $out/app/venues.py
    cp ${./.}/arbitrage.py $out/app/arbitrage.py
    cp ${./.}/wheel_strategy.py $out/app/wheel_strategy.py
    cp ${./.}/options_collector.py $out/app/options_collector.py
  '';

  caBundle = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";

  mkCollectorArgs = name: script: args: description: {
    inherit description;
    after = [
      "network-online.target"
      "postgresql.service"
    ];
    wants = [ "network-online.target" ];

    environment = {
      SSL_CERT_FILE = caBundle;
      NIX_SSL_CERT_FILE = caBundle;
      PYTHONUNBUFFERED = "1";
      # Writable island under ProtectSystem=strict. HOME covers the alert
      # dispatcher's ~/.config state file; FINDATA_CACHE_DIR the findata
      # daily-close cache (the store copy of the repo layout is read-only).
      HOME = "/var/lib/quant-collectors";
      FINDATA_CACHE_DIR = "/var/lib/quant-collectors/findata-cache";
      # CJK font for the dispatcher's PNG share cards (share_card.py).
      SHARE_CARD_FONT = "${pkgs.noto-fonts-cjk-sans}/share/fonts/opentype/noto-cjk/NotoSansCJK-VF.otf.ttc";
    };

    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pythonEnv}/bin/python ${app}/app/${script}${
        lib.optionalString (args != "") " ${args}"
      }";
      EnvironmentFile = cfg.environmentFile;
      User = cfg.user;
      Group = cfg.group;
      StateDirectory = "quant-collectors";

      # Same hardening profile as the nautilus-* services.
      CapabilityBoundingSet = "";
      LockPersonality = true;
      NoNewPrivileges = true;
      PrivateDevices = true;
      PrivateTmp = true;
      ProtectClock = true;
      ProtectControlGroups = true;
      ProtectHome = true;
      ProtectHostname = true;
      ProtectKernelLogs = true;
      ProtectKernelModules = true;
      ProtectKernelTunables = true;
      ProtectSystem = "strict";
      RestrictAddressFamilies = "AF_INET AF_INET6 AF_UNIX";
      RestrictNamespaces = true;
      RestrictRealtime = true;
      RestrictSUIDSGID = true;
      SystemCallArchitectures = "native";
      SystemCallFilter = "@system-service";
    };
  };

  mkCollector =
    name: script: description:
    mkCollectorArgs name script "" description;

  # Long-running loop variant (signal evaluator / alert dispatcher poll on
  # their own interval env var) — same env + hardening, but restart forever.
  mkDaemon =
    name: script: description:
    let
      unit = mkCollector name script description;
    in
    unit
    // {
      wantedBy = [ "multi-user.target" ];
      serviceConfig = unit.serviceConfig // {
        Type = "simple";
        Restart = "always";
        RestartSec = "10s";
      };
    };
in
{
  options.services.quant-collectors = {
    enable = mkEnableOption "quant data collectors (news RSS + market stress index) writing to the local TimescaleDB";

    ccxtPackage = mkOption {
      type = types.package;
      default = pkgs.ccxt;
      defaultText = literalExpression "pkgs.ccxt";
      description = ''
        The ccxt python package (nur pkgs/ccxt; not in nixpkgs) used by the executor that
        runs the house strategies on exchanges NautilusTrader has no adapter for.
      '';
    };

    executorVenues = mkOption {
      type = types.str;
      default = "gate:dry_run,htx:dry_run";
      description = ''
        EXEC_VENUES for ccxt_executor.py: comma list of <ccxt id>:<dry_run|testnet>.
        testnet/live need <VENUE>_API_KEY / _API_SECRET in the environment file; live is
        refused unless EXEC_ALLOW_LIVE=1 is also set there (crypto stays testnet).
      '';
    };

    environmentFile = mkOption {
      type = types.path;
      example = "/run/secrets/quant-collectors.env";
      description = ''
        EnvironmentFile providing TIMESCALE_URL (postgres DSN for the quant role).
        Use sops-nix templates so the password never lands in the Nix store.
      '';
    };

    newsInterval = mkOption {
      type = types.str;
      default = "*:04/20";
      description = "OnCalendar spec for the news collector (default: every 20 min).";
    };

    stressInterval = mkOption {
      type = types.str;
      default = "*:31";
      description = "OnCalendar spec for the stress index (default: hourly at :31).";
    };

    marketInterval = mkOption {
      type = types.str;
      default = "*:08/30";
      description = "OnCalendar spec for the market collector (default: every 30 min at :08/:38).";
    };

    optionsInterval = mkOption {
      type = types.str;
      default = "*:06/15";
      description = "OnCalendar spec for the 5-venue options & Dual-Investment collector.";
    };

    semiInterval = mkOption {
      type = types.str;
      default = "*-*-* 22:20:00 UTC";
      description = ''
        OnCalendar spec for the semi-universe refresh (default: daily 22:20 UTC,
        after the US close so the daily bars are final).
      '';
    };

    user = mkOption {
      type = types.str;
      default = "nautilus";
      description = "User to run the collectors as (shared with the nautilus services).";
    };

    group = mkOption {
      type = types.str;
      default = "nautilus";
      description = "Primary group for the service user.";
    };
  };

  config = mkIf cfg.enable {
    users.users = mkIf (cfg.user == "nautilus") {
      nautilus = {
        isSystemUser = true;
        group = cfg.group;
        description = mkDefault "nautilus services runner";
      };
    };
    users.groups = mkIf (cfg.group == "nautilus") { nautilus = { }; };

    systemd.services.quant-news-collector =
      mkCollector "quant-news-collector" "news_collector.py"
        "Quant market news collector — curated RSS → quant.news_items (headlines verbatim)";
    systemd.services.quant-stress-index =
      mkCollector "quant-stress-index" "stress_index.py"
        "Quant market stress index — explainable FNG/VIX/funding/breadth composite → quant.market_stress";

    systemd.timers.quant-news-collector = {
      description = "News collection every 20 minutes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.newsInterval;
        Persistent = true;
      };
    };
    systemd.timers.quant-stress-index = {
      description = "Market stress index hourly";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.stressInterval;
        Persistent = true;
      };
    };

    # Moved off the game box 2026-07-29 (same reason as news/stress: 7×24 next
    # to the DB, box power-off must not stall the dashboard).
    systemd.services.quant-market-collector =
      mkCollector "quant-market-collector" "market_collector.py"
        "Quant market collector — Binance spot snapshot + klines → quant.market_snapshots / ohlc";
    systemd.timers.quant-market-collector = {
      description = "Market snapshot every 30 minutes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.marketInterval;
        Persistent = true;
      };
    };

    systemd.services.quant-options-collector =
      mkCollector "quant-options-collector" "options_collector.py"
        "Quant options & Dual-Investment collector — 5 venues → quant.options_snapshots";
    systemd.timers.quant-options-collector = {
      description = "Cross-venue options & Dual-Investment snapshot every 15 minutes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.optionsInterval;
        Persistent = true;
      };
    };

    # Refreshes quant.semi_universe (NVDA supply-chain metrics from Yahoo).
    # Was a manual script until 2026-07-30 and went a month stale, which cost
    # the stress index its breadth component and narrowed the equity symbols
    # users may build signals on.
    systemd.services.quant-semi-analysis =
      mkCollectorArgs "quant-semi-analysis" "semi_analysis.py" "--load"
        "Quant semi-universe refresh — NVDA supply chain metrics → quant.semi_universe";
    systemd.timers.quant-semi-analysis = {
      description = "Semi-universe refresh daily after the US close";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = cfg.semiInterval;
        Persistent = true;
        RandomizedDelaySec = "5m";
      };
    };

    # Operator alerts when something silently stops (failed/stopped units, stale
    # tables, public API down, the game box's heartbeat). Its peer runs on the game
    # box (--role desk); they watch each other via quant.health_heartbeats.
    systemd.services.quant-health-check =
      mkCollectorArgs "quant-health-check" "health_check.py" "--role server"
        "Quant health check (server role) — alerts the operator chat when something silently stops"
      // {
        path = [ pkgs.systemd ];
      };
    systemd.timers.quant-health-check = {
      description = "Quant health check every 10 minutes";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*:02/10";
        Persistent = false;
      };
    };

    # Runs the house strategies (trend signal follower + smart DCA) on Gate / HTX via ccxt.
    systemd.services.quant-executor =
      let
        unit =
          mkDaemon "quant-executor" "ccxt_executor.py"
            "Quant ccxt executor — house strategies on Gate/HTX (dry-run/testnet by default)";
      in
      unit
      // {
        environment = unit.environment // {
          EXEC_VENUES = cfg.executorVenues;
        };
      };

    systemd.services.quant-signal-evaluator =
      mkDaemon "quant-signal-evaluator" "signal_evaluator.py"
        "Quant user-signal evaluator loop — quant.user_signals rules → quant.signal_fires";
    # SINGLE getUpdates consumer for the Telegram bot — never run a second
    # copy anywhere (long-polling conflicts break /start binding).
    systemd.services.quant-alert-dispatcher =
      mkDaemon "quant-alert-dispatcher" "alert_dispatcher.py"
        "Quant alert dispatcher loop — pending pushes + Telegram /start binding";
  };
}
