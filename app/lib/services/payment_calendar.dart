import '../models/planned_payment_model.dart';
import '../models/subscription_model.dart';
import 'payment_schedule.dart';

/// Kinds shown on the «Платежи» tab, in display order.
enum PaymentsSection { subscriptions, recurring, oneOff }

PaymentsSection paymentsSectionForKind(PlannedPaymentKind? kind) =>
    kind == PlannedPaymentKind.oneOff
        ? PaymentsSection.oneOff
        : PaymentsSection.recurring;

/// One due date of a subscription or planned payment, paid or not.
class PaymentOccurrence {
  const PaymentOccurrence({
    required this.section,
    required this.id,
    required this.name,
    required this.date,
    required this.amount,
    required this.currency,
    required this.paid,
    required this.overdue,
    required this.isNext,
    required this.reminderDays,
    this.subscription,
    this.payment,
  });

  final PaymentsSection section;
  final int? id;
  final String name;

  /// Civil due date (or, for a paid subscription, the payment date).
  final DateTime date;
  final double amount;
  final String currency;
  final bool paid;

  /// An unpaid planned payment whose due date has passed.
  final bool overdue;

  /// The current open due date: the only one reminders are scheduled for.
  final bool isNext;
  final List<int> reminderDays;
  final SubscriptionModel? subscription;
  final PlannedPaymentModel? payment;
}

/// Every occurrence between [from] and [to] inclusive. Unpaid ones come from
/// the anchored schedules (`payment_schedule.dart`), paid ones from records.
/// Archived items contribute only their paid records.
List<PaymentOccurrence> paymentOccurrences({
  required Iterable<SubscriptionModel> subscriptions,
  required Iterable<PlannedPaymentModel> payments,
  required DateTime from,
  required DateTime to,
  required DateTime today,
}) {
  final first = dateOnly(from);
  final last = dateOnly(to);
  bool inRange(DateTime day) => !day.isBefore(first) && !day.isAfter(last);
  final result = <PaymentOccurrence>[];

  for (final item in subscriptions) {
    final paidRecords = {
      for (final record in [
        ...item.payments,
        if (item.lastPayment != null) item.lastPayment!,
      ])
        record.id ?? record.paidAt.millisecondsSinceEpoch: record,
    };
    for (final record in paidRecords.values) {
      final day = dateOnly(record.paidAt.toLocal());
      if (!inRange(day)) continue;
      result.add(PaymentOccurrence(
        section: PaymentsSection.subscriptions,
        id: item.id,
        name: item.name,
        date: day,
        amount: record.amount,
        currency: record.currency,
        paid: true,
        overdue: false,
        isNext: false,
        reminderDays: const [],
        subscription: item,
      ));
    }
    if (item.isArchived) continue;
    final next = dateOnly(item.nextPaymentDate.toLocal());
    final schedule =
        PaymentSchedule(anchor: next, interval: item.billingInterval);
    for (final day in schedule.between(next.isAfter(first) ? next : first, last,
        limit: 400)) {
      result.add(PaymentOccurrence(
        section: PaymentsSection.subscriptions,
        id: item.id,
        name: item.name,
        date: day,
        amount: item.expectedAmount,
        currency: item.currency,
        paid: false,
        overdue: false,
        isNext: day == next,
        reminderDays: item.effectiveReminderDays,
        subscription: item,
      ));
    }
  }

  for (final item in payments) {
    final section = paymentsSectionForKind(item.kind);
    final records = {
      for (final record in [
        ...item.records,
        if (item.lastRecord != null) item.lastRecord!,
      ])
        record.id ?? record.dueDate.millisecondsSinceEpoch: record,
    };
    for (final record in records.values) {
      if (!inRange(record.dueDate)) continue;
      result.add(PaymentOccurrence(
        section: section,
        id: item.id,
        name: item.name,
        date: record.dueDate,
        amount: record.amount,
        currency: record.currency,
        paid: true,
        overdue: false,
        isNext: false,
        reminderDays: const [],
        payment: item,
      ));
    }
    if (!item.isOpen) continue;
    final next = item.nextDueDate;
    final schedule = item.schedule;
    final days = schedule == null
        ? [if (inRange(next)) next]
        : schedule
            .between(next.isAfter(first) ? next : first, last, limit: 400)
            .where((day) => !day.isBefore(next));
    for (final day in days) {
      result.add(PaymentOccurrence(
        section: section,
        id: item.id,
        name: item.name,
        date: day,
        amount: item.expectedAmount,
        currency: item.currency,
        paid: false,
        overdue: day.isBefore(today),
        isNext: day == next,
        reminderDays: item.reminderDays,
        payment: item,
      ));
    }
  }
  result.sort(_byDate);
  return result;
}

int _byDate(PaymentOccurrence a, PaymentOccurrence b) {
  final byDate = a.date.compareTo(b.date);
  if (byDate != 0) return byDate;
  return a.section.index.compareTo(b.section.index);
}

/// Sums of one month. Amounts in other currencies than [currency] are left
/// out of the sums and listed in [otherCurrencies].
class PaymentCalendarMonth {
  PaymentCalendarMonth._({
    required this.month,
    required this.currency,
    required this.occurrences,
    required this.total,
    required this.kindTotals,
    required this.daySums,
    required this.overdueDays,
    required this.otherCurrencies,
  });

  factory PaymentCalendarMonth.build({
    required DateTime month,
    required Iterable<SubscriptionModel> subscriptions,
    required Iterable<PlannedPaymentModel> payments,
    required DateTime today,
  }) {
    final start = DateTime(month.year, month.month);
    final end = DateTime(month.year, month.month + 1, 0);
    final occurrences = paymentOccurrences(
      subscriptions: subscriptions,
      payments: payments,
      from: start,
      to: end,
      today: today,
    );
    final currencies = <String, int>{};
    for (final item in occurrences) {
      currencies.update(item.currency, (n) => n + 1, ifAbsent: () => 1);
    }
    final currency = currencies.containsKey('RUB') || currencies.isEmpty
        ? 'RUB'
        : (currencies.entries.toList()
              ..sort((a, b) => b.value.compareTo(a.value)))
            .first
            .key;
    final kindTotals = {for (final s in PaymentsSection.values) s: 0.0};
    final daySums = <int, double>{};
    final overdueDays = <int>{};
    final other = <String, double>{};
    var total = 0.0;
    for (final item in occurrences) {
      if (item.overdue) overdueDays.add(item.date.day);
      if (item.currency != currency) {
        other.update(item.currency, (v) => v + item.amount,
            ifAbsent: () => item.amount);
        continue;
      }
      total += item.amount;
      kindTotals[item.section] = kindTotals[item.section]! + item.amount;
      daySums.update(item.date.day, (v) => v + item.amount,
          ifAbsent: () => item.amount);
    }
    return PaymentCalendarMonth._(
      month: start,
      currency: currency,
      occurrences: occurrences,
      total: total,
      kindTotals: kindTotals,
      daySums: daySums,
      overdueDays: overdueDays,
      otherCurrencies: other,
    );
  }

  /// First day of the month.
  final DateTime month;
  final String currency;
  final List<PaymentOccurrence> occurrences;
  final double total;
  final Map<PaymentsSection, double> kindTotals;
  final Map<int, double> daySums;
  final Set<int> overdueDays;
  final Map<String, double> otherCurrencies;

  int get daysInMonth => DateTime(month.year, month.month + 1, 0).day;

  List<PaymentOccurrence> on(int day) => [
        for (final item in occurrences)
          if (item.date.day == day) item
      ];
}

/// Unpaid items due within [days] days from [today], overdue ones first.
List<PaymentOccurrence> upcomingPayments({
  required Iterable<SubscriptionModel> subscriptions,
  required Iterable<PlannedPaymentModel> payments,
  required DateTime today,
  int days = 7,
}) {
  var from = today;
  for (final item in payments) {
    if (item.isOpen && item.nextDueDate.isBefore(from)) from = item.nextDueDate;
  }
  final items = paymentOccurrences(
    subscriptions: subscriptions,
    payments: payments,
    from: from,
    to: DateTime(today.year, today.month, today.day + days - 1),
    today: today,
  ).where((item) => !item.paid && (item.overdue || !item.date.isBefore(today)));
  return items.toList()
    ..sort((a, b) {
      if (a.overdue != b.overdue) return a.overdue ? -1 : 1;
      return _byDate(a, b);
    });
}

/// Heat step of a day sum: 0 (nothing) to 4 (darkest), in roubles.
int paymentHeatLevel(double sum) => sum <= 0
    ? 0
    : sum < 500
        ? 1
        : sum < 2000
            ? 2
            : sum < 5000
                ? 3
                : 4;

/// «750», «6,5к», «15,2к».
String shortPaymentAmount(double amount) {
  if (amount >= 1000) {
    final tenths = (amount / 100).round() / 10;
    final text = tenths == tenths.roundToDouble()
        ? tenths.toStringAsFixed(0)
        : tenths.toStringAsFixed(1).replaceAll('.', ',');
    return '$textк';
  }
  return amount.round().toString();
}

String paymentKindLabel(PaymentsSection section) => switch (section) {
      PaymentsSection.subscriptions => 'Подписка',
      PaymentsSection.recurring => 'Регулярный',
      PaymentsSection.oneOff => 'Разовый',
    };

/// What the reminder model knows about [item]: «напомню 4 декабря»,
/// «напомнили 30 ноября», «спишется автоматически», «без напоминаний».
String paymentReminderState(PaymentOccurrence item, DateTime today) {
  final subscription = item.section == PaymentsSection.subscriptions;
  if (item.paid) return 'оплачено';
  if (item.overdue) return 'просрочен';
  if (!item.isNext || item.reminderDays.isEmpty) {
    return subscription ? 'спишется автоматически' : 'без напоминаний';
  }
  final dates = [
    for (final days in item.reminderDays)
      DateTime(item.date.year, item.date.month, item.date.day - days),
  ]..sort();
  final upcoming = dates.where((day) => !day.isBefore(today)).firstOrNull;
  if (upcoming != null) {
    return upcoming == today
        ? 'напомню сегодня'
        : 'напомню ${dayMonthLabel(upcoming)}';
  }
  if (subscription) return 'спишется автоматически';
  return 'напомнили ${dayMonthLabel(dates.last)}';
}

const _genitiveMonths = [
  'января',
  'февраля',
  'марта',
  'апреля',
  'мая',
  'июня',
  'июля',
  'августа',
  'сентября',
  'октября',
  'ноября',
  'декабря',
];

const _shortMonths = [
  'янв',
  'фев',
  'мар',
  'апр',
  'мая',
  'июн',
  'июл',
  'авг',
  'сен',
  'окт',
  'ноя',
  'дек',
];

/// «4 декабря».
String dayMonthLabel(DateTime day) =>
    '${day.day} ${_genitiveMonths[day.month - 1]}';

/// «4 дек».
String shortDayMonthLabel(DateTime day) =>
    '${day.day} ${_shortMonths[day.month - 1]}';

/// «1 платёж», «3 платежа», «5 платежей».
String paymentCountLabel(int count) {
  final mod10 = count % 10;
  final mod100 = count % 100;
  final word = mod10 == 1 && mod100 != 11
      ? 'платёж'
      : mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)
          ? 'платежа'
          : 'платежей';
  return '$count $word';
}
