//+------------------------------------------------------------------+
//| ExportJournal.mq5                                                |
//| Exports deal history + candles around every trade to CSV files   |
//| in MQL5/Files/journal. An external Python script builds notes.   |
//+------------------------------------------------------------------+
#property copyright "Trading journal"
#property version   "1.00"
#property script_show_inputs

input int    InpDays        = 30;        // Export trades from the last N days (0 = whole history)
input int    InpLoopMinutes = 0;         // 0 = run once, >0 = keep re-exporting every N minutes
input int    InpMaxBars     = 1500;      // Skip a chart timeframe if it would need more bars than this
input string InpFolder      = "journal"; // Sub-folder inside MQL5/Files

// Which chart timeframes to export (true = on). Keep journal.py TIMEFRAMES in sync.
input bool   TF_W1  = true;   // Weekly
input bool   TF_D1  = true;   // Daily
input bool   TF_H4  = true;   // 4 hours
input bool   TF_H1  = true;   // 1 hour
input bool   TF_M15 = true;   // 15 minutes
input bool   TF_M5  = true;   // 5 minutes

#define NTF 6
ENUM_TIMEFRAMES TFS[NTF]    = {PERIOD_W1, PERIOD_D1, PERIOD_H4, PERIOD_H1, PERIOD_M15, PERIOD_M5};
string          TFN[NTF]    = {"W1", "D1", "H4", "H1", "M15", "M5"};
// bars shown before entry / after exit on each chart
int             BEFORE[NTF] = {26, 60, 90, 72, 96, 96};
int             AFTER[NTF]  = {2,  5,  12, 12, 24, 24};
bool            USE[NTF];

string Num(double v) { return DoubleToString(v, 8); }

int FindPos(const ulong &arr[], ulong id)
{
   for(int i = 0; i < ArraySize(arr); i++)
      if(arr[i] == id) return i;
   return -1;
}

//--- candles around one trade -> rates_<position>_<TF>.csv
void ExportRates(ulong pid, string sym, int f, datetime t1, datetime t2)
{
   int sec = PeriodSeconds(TFS[f]);
   datetime a = t1 - (datetime)(BEFORE[f] * sec);
   datetime b = t2 + (datetime)(AFTER[f] * sec);

   MqlRates r[];
   int n = 0;
   for(int k = 0; k < 4 && n <= 0; k++)
   {
      n = CopyRates(sym, TFS[f], a, b, r);
      if(n <= 0) Sleep(400);   // terminal may still be downloading history
   }
   if(n <= 0)
   {
      PrintFormat("No %s candles for %s (position %I64u)", TFN[f], sym, pid);
      return;
   }
   if(n > InpMaxBars)
   {
      PrintFormat("Skipped %s chart for position %I64u: %d bars", TFN[f], pid, n);
      return;
   }

   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   string path = InpFolder + "\\rates_" + (string)pid + "_" + TFN[f] + ".csv";
   int h = FileOpen(path, FILE_WRITE | FILE_CSV | FILE_ANSI, ',');
   if(h == INVALID_HANDLE) return;
   FileWrite(h, "time", "open", "high", "low", "close", "volume");
   for(int i = 0; i < n; i++)
      FileWrite(h, (long)r[i].time,
                DoubleToString(r[i].open,  digits),
                DoubleToString(r[i].high,  digits),
                DoubleToString(r[i].low,   digits),
                DoubleToString(r[i].close, digits),
                (long)r[i].tick_volume);
   FileClose(h);
}

void ExportAll()
{
   USE[0] = TF_W1;  USE[1] = TF_D1;  USE[2] = TF_H4;
   USE[3] = TF_H1;  USE[4] = TF_M15; USE[5] = TF_M5;

   datetime now   = TimeCurrent();
   datetime since = (InpDays > 0) ? now - (datetime)(InpDays * 86400) : 0;

   if(!HistorySelect(0, now)) { Print("HistorySelect failed: ", GetLastError()); return; }
   FolderCreate(InpFolder);

   int total = HistoryDealsTotal();
   int h = FileOpen(InpFolder + "\\deals.csv", FILE_WRITE | FILE_CSV | FILE_ANSI, ',');
   if(h == INVALID_HANDLE) { Print("Cannot write deals.csv, error ", GetLastError()); return; }
   FileWrite(h, "ticket", "position_id", "time", "symbol", "type", "entry", "reason",
             "volume", "price", "sl", "tp", "commission", "swap", "fee", "profit");

   ulong    pos[];
   string   psym[];
   datetime pfirst[], plast[];

   for(int i = 0; i < total; i++)
   {
      ulong t = HistoryDealGetTicket(i);
      if(t == 0) continue;

      long     type   = HistoryDealGetInteger(t, DEAL_TYPE);
      long     entry  = HistoryDealGetInteger(t, DEAL_ENTRY);
      long     reason = HistoryDealGetInteger(t, DEAL_REASON);
      ulong    pid    = (ulong)HistoryDealGetInteger(t, DEAL_POSITION_ID);
      ulong    order  = (ulong)HistoryDealGetInteger(t, DEAL_ORDER);
      datetime tm     = (datetime)HistoryDealGetInteger(t, DEAL_TIME);
      string   sym    = HistoryDealGetString(t, DEAL_SYMBOL);

      double sl = 0, tp = 0;
      if(order > 0)
      {
         sl = HistoryOrderGetDouble(order, ORDER_SL);
         tp = HistoryOrderGetDouble(order, ORDER_TP);
      }

      FileWrite(h, (long)t, (long)pid, (long)tm, sym, type, entry, reason,
                Num(HistoryDealGetDouble(t, DEAL_VOLUME)),
                Num(HistoryDealGetDouble(t, DEAL_PRICE)),
                Num(sl), Num(tp),
                Num(HistoryDealGetDouble(t, DEAL_COMMISSION)),
                Num(HistoryDealGetDouble(t, DEAL_SWAP)),
                Num(HistoryDealGetDouble(t, DEAL_FEE)),
                Num(HistoryDealGetDouble(t, DEAL_PROFIT)));

      // remember first/last deal time of every real trade position
      if((type == DEAL_TYPE_BUY || type == DEAL_TYPE_SELL) && pid > 0)
      {
         int k = FindPos(pos, pid);
         if(k < 0)
         {
            k = ArraySize(pos);
            ArrayResize(pos, k + 1, 256);
            ArrayResize(psym, k + 1, 256);
            ArrayResize(pfirst, k + 1, 256);
            ArrayResize(plast, k + 1, 256);
            pos[k] = pid; psym[k] = sym; pfirst[k] = tm; plast[k] = tm;
         }
         else
         {
            if(tm < pfirst[k]) pfirst[k] = tm;
            if(tm > plast[k])  plast[k]  = tm;
         }
      }
   }
   FileClose(h);

   // candles for every position that falls inside the export window
   int exported = 0;
   for(int k = 0; k < ArraySize(pos); k++)
   {
      if(plast[k] < since) continue;
      SymbolSelect(psym[k], true);
      for(int f = 0; f < NTF; f++)
         if(USE[f]) ExportRates(pos[k], psym[k], f, pfirst[k], plast[k]);
      exported++;
   }

   // account info (used by the Python script to sanity-check the balance)
   int ha = FileOpen(InpFolder + "\\account.csv", FILE_WRITE | FILE_CSV | FILE_ANSI, ',');
   if(ha != INVALID_HANDLE)
   {
      FileWrite(ha, "login", "server", "currency", "balance", "equity", "exported_at");
      FileWrite(ha, (long)AccountInfoInteger(ACCOUNT_LOGIN),
                AccountInfoString(ACCOUNT_SERVER),
                AccountInfoString(ACCOUNT_CURRENCY),
                Num(AccountInfoDouble(ACCOUNT_BALANCE)),
                Num(AccountInfoDouble(ACCOUNT_EQUITY)),
                (long)now);
      FileClose(ha);
   }

   PrintFormat("ExportJournal: %d deals, candles for %d positions -> MQL5/Files/%s",
               total, exported, InpFolder);
}

void OnStart()
{
   do
   {
      ExportAll();
      if(InpLoopMinutes <= 0) break;
      for(int s = 0; s < InpLoopMinutes * 60 && !IsStopped(); s++)
         Sleep(1000);
   }
   while(!IsStopped());
}
