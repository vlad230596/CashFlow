import 'package:cashflow/models/card_model.dart';
import 'package:cashflow/models/planned_payment_model.dart';
import 'package:cashflow/models/subscription_model.dart';
import 'package:cashflow/providers/data_provider.dart';
import 'package:cashflow/screens/home_screen.dart';
import 'package:cashflow/screens/payments_hub_screen.dart';
import 'package:cashflow/screens/planned_payments_screen.dart';
import 'package:cashflow/services/business_clock.dart';
import 'package:cashflow/services/payment_calendar.dart';
import 'package:cashflow/theme/cashflow_theme.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'support/fake_reminders.dart';
import 'support/mcc_test_cache.dart';

const _monthly = BillingInterval(count: 1, unit: BillingIntervalUnit.months);

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('Платежи opens in calendar mode by default', (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const HomeScreen()));
    await tester.tap(find.byKey(const ValueKey('shell-destination-Платежи')));
    await tester.pumpAndSettle();

    final hub = tester.state<PaymentsHubScreenState>(
      find.byType(PaymentsHubScreen),
    );
    expect(hub.mode, PaymentsViewMode.calendar);
    expect(
        find.byKey(const ValueKey('payments-calendar-card')), findsOneWidget);
    expect(find.text('Декабрь 2026'), findsOneWidget);
    expect(find.text('Ближайшие 7 дней'), findsOneWidget);
    expect(find.byKey(const ValueKey('payments-section-subscriptions')),
        findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('month grid shows day sums, kind totals and rings',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1200));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();

    String sum(int day) => tester
        .widget<Text>(find.byKey(ValueKey('payments-calendar-sum-$day')))
        .data!;
    expect(sum(1), '750');
    expect(sum(2), '300');
    expect(sum(3), '4,6к');
    expect(sum(5), '500');
    expect(sum(10), '6,5к');
    expect(find.byKey(const ValueKey('payments-calendar-sum-4')), findsNothing);
    expect(
      tester
          .widget<Text>(find.byKey(const ValueKey('payments-calendar-total')))
          .data,
      '14297 ₽',
    );
    for (final (section, text) in [
      (PaymentsSection.subscriptions, '548 ₽'),
      (PaymentsSection.recurring, '6950 ₽'),
      (PaymentsSection.oneOff, '6799 ₽'),
    ]) {
      expect(
        find.descendant(
          of: find.byKey(ValueKey('payments-kind-total-${section.name}')),
          matching: find.text(text),
        ),
        findsOneWidget,
      );
    }

    BorderSide side(int day) => (tester
            .widget<Material>(
                find.byKey(ValueKey('payments-calendar-day-$day')))
            .shape! as RoundedRectangleBorder)
        .side;
    final scheme =
        Theme.of(tester.element(find.byType(PaymentsHubScreen))).colorScheme;
    expect(side(1).color, scheme.error, reason: 'overdue day');
    expect(side(1).width, 2);
    expect(side(3).color, CashFlowTheme.blue, reason: 'today');
    expect(side(4).width, 1);

    // The darkest step carries white text.
    expect(
      tester
          .widget<Text>(find.byKey(const ValueKey('payments-calendar-sum-10')))
          .style!
          .color,
      Colors.white,
    );

    double opacity(int day) => tester
        .widget<Opacity>(find.ancestor(
          of: find.byKey(ValueKey('payments-calendar-day-$day')),
          matching: find.byType(Opacity),
        ))
        .opacity;
    expect(opacity(2), lessThan(1), reason: 'past paid day is dimmed');
    expect(opacity(1), 1, reason: 'overdue day stays bright');
    expect(tester.takeException(), isNull);
  });

  testWidgets('calendar collapses to one line and stays collapsed',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _provider();

    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    expect(
        find.byKey(const ValueKey('payments-calendar-day-1')), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('payments-calendar-collapse')));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('payments-calendar-day-1')), findsNothing);
    expect(find.byKey(const ValueKey('payments-kind-bar')), findsOneWidget);
    expect(
        find.byKey(const ValueKey('payments-calendar-total')), findsOneWidget);
    expect(find.text('Декабрь 2026'), findsOneWidget);
    expect(find.byKey(const ValueKey('payments-upcoming-summary')),
        findsOneWidget);
    final preferences = await SharedPreferences.getInstance();
    expect(preferences.getBool(paymentsCalendarCollapsedKey), isTrue);

    // A fresh screen restores the collapsed card.
    await tester.pumpWidget(const SizedBox());
    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('payments-calendar-day-1')), findsNothing);

    await tester.tap(find.byKey(const ValueKey('payments-calendar-collapse')));
    await tester.pumpAndSettle();
    expect(
        find.byKey(const ValueKey('payments-calendar-day-1')), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('the chosen mode is remembered', (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _provider();

    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('payments-mode-list')));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('payments-section-recurring')),
        findsOneWidget);

    await tester.pumpWidget(const SizedBox());
    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    final hub = tester.state<PaymentsHubScreenState>(
      find.byType(PaymentsHubScreen),
    );
    expect(hub.mode, PaymentsViewMode.list);
    expect(tester.takeException(), isNull);
  });

  testWidgets('tapping a day lists its payments and opens details',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('payments-calendar-day-3')));
    await tester.pumpAndSettle();

    final sheet = find.byKey(const ValueKey('payments-day-sheet'));
    expect(sheet, findsOneWidget);
    expect(find.descendant(of: sheet, matching: find.text('3 декабря')),
        findsOneWidget);
    expect(find.descendant(of: sheet, matching: find.text('Музыка')),
        findsOneWidget);
    await tester
        .tap(find.byKey(const ValueKey('payments-day-item-recurring-11')));
    await tester.pumpAndSettle();

    expect(find.byType(PlannedPaymentDetails), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('upcoming list puts overdue first and shows reminder state',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1400));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();

    expect(
      tester
          .widget<Text>(find.byKey(const ValueKey('payments-upcoming-summary')))
          .data,
      '5998 ₽ · 5 платежей',
    );
    final keys = [
      'payments-upcoming-recurring-10-12-1',
      'payments-upcoming-subscriptions-1-12-3',
      'payments-upcoming-recurring-11-12-3',
      'payments-upcoming-recurring-12-12-5',
      'payments-upcoming-subscriptions-2-12-8',
    ];
    final tops = [
      for (final key in keys) tester.getTopLeft(find.byKey(ValueKey(key))).dy,
    ];
    expect(tops, orderedEquals([...tops]..sort()));
    expect(find.byKey(const ValueKey('payments-upcoming-oneOff-20-12-10')),
        findsNothing);
    expect(find.text('Регулярный · просрочен'), findsOneWidget);
    expect(find.text('Подписка · спишется автоматически'), findsOneWidget);
    expect(find.text('Регулярный · напомнили 30 ноября'), findsOneWidget);
    expect(find.text('Подписка · напомню 7 декабря'), findsOneWidget);
    expect(find.text('Сегодня'), findsNWidgets(2));
    expect(tester.takeException(), isNull);
  });

  testWidgets('month navigation follows the payment schedules', (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1000));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('payments-calendar-next')));
    await tester.pumpAndSettle();

    expect(find.text('Январь 2027'), findsOneWidget);
    String sum(int day) => tester
        .widget<Text>(find.byKey(ValueKey('payments-calendar-sum-$day')))
        .data!;
    // Monthly items repeat on their day, the weekly one every 7 days.
    expect(sum(1), '750');
    expect(sum(2), '500');
    expect(sum(3), '4,6к');
    expect(sum(9), '500');
    expect(find.byKey(const ValueKey('payments-calendar-sum-10')), findsNothing,
        reason: 'one-off payments do not repeat');
    expect(tester.takeException(), isNull);
  });

  testWidgets('expanded width puts the calendar beside the upcoming list',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(1100, 900));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester.pumpWidget(_app(_provider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();

    final card = tester.getRect(
      find.byKey(const ValueKey('payments-calendar-card')),
    );
    final upcoming = tester.getRect(find.text('Ближайшие 7 дней'));
    expect(upcoming.left, greaterThan(card.right));
    expect(tester.takeException(), isNull);
  });

  test('amount abbreviations, counts and heat steps', () {
    expect(shortPaymentAmount(750), '750');
    expect(shortPaymentAmount(6499), '6,5к');
    expect(shortPaymentAmount(15200), '15,2к');
    expect(shortPaymentAmount(2000), '2к');
    expect(paymentCountLabel(1), '1 платёж');
    expect(paymentCountLabel(3), '3 платежа');
    expect(paymentCountLabel(5), '5 платежей');
    expect(paymentCountLabel(12), '12 платежей');
    expect(paymentCountLabel(22), '22 платежа');
    expect([0, 149, 750, 4599, 6499].map((s) => paymentHeatLevel(s.toDouble())),
        [0, 1, 2, 3, 4]);
  });
}

Widget _app(DataProvider provider, Widget home) => ChangeNotifierProvider.value(
      value: provider,
      child: MaterialApp(theme: CashFlowTheme.light(), home: home),
    );

/// Today is Thursday, 3 December 2026 (Moscow).
_TestDataProvider _provider() {
  final provider = _TestDataProvider();
  provider.cards = [CardModel(id: 3, lastFourDigits: '1234')];
  provider.subscriptions = [
    SubscriptionModel(
      id: 1,
      name: 'Музыка',
      kind: SubscriptionKind.subscription,
      expectedAmount: 399,
      currency: 'RUB',
      cardId: 3,
      billingInterval: _monthly,
      nextPaymentDate: DateTime(2026, 12, 3),
    ),
    SubscriptionModel(
      id: 2,
      name: 'Облако',
      kind: SubscriptionKind.subscription,
      expectedAmount: 149,
      currency: 'RUB',
      cardId: 3,
      billingInterval: _monthly,
      nextPaymentDate: DateTime(2026, 12, 8),
      reminderDays: const [1],
    ),
  ];
  provider.plannedPayments = [
    PlannedPaymentModel(
      id: 10,
      name: 'Интернет',
      kind: PlannedPaymentKind.recurring,
      expectedAmount: 750,
      currency: 'RUB',
      interval: _monthly,
      nextDueDate: DateTime(2026, 12, 1),
    ),
    PlannedPaymentModel(
      id: 11,
      name: 'Детский сад',
      kind: PlannedPaymentKind.recurring,
      expectedAmount: 4200,
      currency: 'RUB',
      interval: _monthly,
      nextDueDate: DateTime(2026, 12, 3),
      reminderDays: const [3],
    ),
    PlannedPaymentModel(
      id: 12,
      name: 'Уборка',
      kind: PlannedPaymentKind.recurring,
      expectedAmount: 500,
      currency: 'RUB',
      interval:
          const BillingInterval(count: 1, unit: BillingIntervalUnit.weeks),
      nextDueDate: DateTime(2026, 12, 5),
    ),
    PlannedPaymentModel(
      id: 20,
      name: 'Страховка',
      kind: PlannedPaymentKind.oneOff,
      expectedAmount: 6499,
      currency: 'RUB',
      nextDueDate: DateTime(2026, 12, 10),
    ),
    PlannedPaymentModel(
      id: 21,
      name: 'Налог',
      kind: PlannedPaymentKind.oneOff,
      expectedAmount: 300,
      currency: 'RUB',
      nextDueDate: DateTime(2026, 12, 2),
      isCompleted: true,
      lastRecord: PlannedPaymentRecord(
        id: 1,
        dueDate: DateTime(2026, 12, 2),
        paidAt: DateTime(2026, 12, 2),
        amount: 300,
        currency: 'RUB',
      ),
    ),
  ];
  return provider;
}

class _TestDataProvider extends DataProvider {
  _TestDataProvider()
      : super(
          mccCacheStore: isolatedMccCache(),
          reminderNotificationService: FakeReminders(),
          businessClock: BusinessClock(now: () => DateTime.utc(2026, 12, 3, 9)),
        );

  @override
  Future<SubscriptionModel> fetchSubscription(int id) async =>
      subscriptions.firstWhere((item) => item.id == id);

  @override
  Future<PlannedPaymentModel> fetchPlannedPayment(int id) async =>
      plannedPayments.firstWhere((item) => item.id == id);
}
