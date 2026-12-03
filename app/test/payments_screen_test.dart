import 'package:cashflow/models/card_model.dart';
import 'package:cashflow/models/planned_payment_model.dart';
import 'package:cashflow/models/subscription_model.dart';
import 'package:cashflow/providers/data_provider.dart';
import 'package:cashflow/screens/home_screen.dart';
import 'package:cashflow/screens/payments_hub_screen.dart';
import 'package:cashflow/screens/planned_payments_screen.dart';
import 'package:cashflow/screens/subscriptions_screen.dart';
import 'package:cashflow/theme/cashflow_theme.dart';
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:provider/provider.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'support/fake_reminders.dart';
import 'support/mcc_test_cache.dart';

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('Платежи tab shows one list grouped by kind at 360 px',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1600));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();

    await tester.pumpWidget(_app(provider, const HomeScreen()));
    await tester.tap(find.byKey(const ValueKey('shell-destination-Платежи')));
    await tester.pumpAndSettle();
    await _showList(tester);

    final headers = [
      for (final section in PaymentsSection.values)
        find.byKey(ValueKey('payments-section-${section.name}')),
    ];
    for (final header in headers) {
      expect(header, findsOneWidget);
    }
    expect(find.byKey(const ValueKey('payments-section-switch')), findsNothing);
    final tops = [for (final header in headers) tester.getTopLeft(header).dy];
    expect(tops, orderedEquals([...tops]..sort()));

    expect(find.text('Облако'), findsOneWidget);
    expect(find.text('Детский сад'), findsOneWidget);
    expect(find.text('Страховка'), findsOneWidget);
    expect(
        find.byKey(const ValueKey('payments-overdue-banner')), findsOneWidget);
    expect(find.text('Просрочено на 2 дн.'), findsOneWidget);
    expect(find.text('Срок оплаты завтра'), findsOneWidget);

    // Every current item shows its reminders.
    expect(_reminderText(tester, 'subscriptions-1'), 'За 7 дн., За 1 день');
    expect(_reminderText(tester, 'recurring-5'), 'За 1 день');
    expect(_reminderText(tester, 'oneOff-6'), 'Без напоминаний');
    expect(tester.takeException(), isNull);
  });

  testWidgets('reminders are edited and saved from the common list',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1600));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();

    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);
    await tester
        .tap(find.byKey(const ValueKey('payments-reminder-recurring-5')));
    await tester.pumpAndSettle();

    final due = provider.plannedPayments.first.nextDueDate;
    expect(find.text('Срок оплаты: ${_date(due)}'), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('reminder-day-3')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('payments-reminder-save')));
    await tester.pumpAndSettle();

    expect(provider.savedPayments.single.id, 5);
    expect(provider.savedPayments.single.reminderDays, [3, 1]);
    expect(_reminderText(tester, 'recurring-5'), 'За 3 дн., За 1 день');

    // A subscription keeps at least one reminder day.
    await tester
        .tap(find.byKey(const ValueKey('payments-reminder-subscriptions-1')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('reminder-day-7')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('payments-reminder-save')));
    await tester.pumpAndSettle();
    expect(provider.savedSubscriptions.single.reminderDays, [1]);
    expect(_reminderText(tester, 'subscriptions-1'), 'За 1 день');
    expect(tester.takeException(), isNull);
  });

  testWidgets('add button offers all three kinds', (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester
        .pumpWidget(_app(_providerWithPayments(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);
    await tester.tap(find.byKey(const ValueKey('payments-add')));
    await tester.pumpAndSettle();

    expect(find.text('Подписка'), findsOneWidget);
    expect(find.text('Регулярный платёж'), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('payments-add-oneOff')));
    await tester.pumpAndSettle();

    final editor = tester.widget<PlannedPaymentEditScreen>(
      find.byType(PlannedPaymentEditScreen),
    );
    expect(editor.kind, PlannedPaymentKind.oneOff);
    expect(tester.takeException(), isNull);
  });

  testWidgets('empty sections still offer adding an item', (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester
        .pumpWidget(_app(_TestDataProvider(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);

    for (final section in PaymentsSection.values) {
      expect(find.byKey(ValueKey('payments-empty-${section.name}')),
          findsOneWidget);
    }
    await tester
        .tap(find.byKey(const ValueKey('payments-section-add-subscriptions')));
    await tester.pumpAndSettle();
    expect(find.byType(SubscriptionEditScreen), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('history shows archived and paid items without reminders',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1200));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();
    final today = provider.businessToday;
    provider.plannedPayments = [
      ...provider.plannedPayments,
      PlannedPaymentModel(
        id: 7,
        name: 'Налог',
        kind: PlannedPaymentKind.oneOff,
        expectedAmount: 3000,
        currency: 'RUB',
        nextDueDate: DateTime(today.year, today.month, today.day - 10),
        isCompleted: true,
      ),
    ];

    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);
    expect(find.text('Налог'), findsNothing);

    await tester.tap(find.byKey(const ValueKey('payments-history-toggle')));
    await tester.pumpAndSettle();
    expect(find.text('Налог'), findsOneWidget);
    expect(find.text('Детский сад'), findsNothing);
    expect(
        find.byKey(const ValueKey('payments-reminder-oneOff-7')), findsNothing);
    expect(find.byKey(const ValueKey('payments-add')), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('expanded layout shows the list beside the selected details',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(1100, 900));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();

    await tester.pumpWidget(_app(provider, const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);
    expect(find.byType(SubscriptionDetails), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey('payments-entry-oneOff-6')));
    await tester.pumpAndSettle();
    expect(find.byType(SubscriptionDetails), findsNothing);
    expect(find.byType(PlannedPaymentDetails), findsOneWidget);
    expect(find.byKey(const ValueKey('payment-mark-paid')), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('openPayment from a reminder pushes details on a phone',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 800));
    addTearDown(() => tester.binding.setSurfaceSize(null));

    await tester
        .pumpWidget(_app(_providerWithPayments(), const PaymentsHubScreen()));
    await tester.pumpAndSettle();
    await _showList(tester);
    final hub = tester.state<PaymentsHubScreenState>(
      find.byType(PaymentsHubScreen),
    );
    hub.openPayment(6, PlannedPaymentKind.oneOff);
    await tester.pumpAndSettle();

    expect(find.byType(PlannedPaymentDetails), findsOneWidget);
    expect(hub.selection, (section: PaymentsSection.oneOff, id: 6));
    expect(tester.takeException(), isNull);
  });

  test('overview groups by kind and sorts by due date', () {
    final today = DateTime(2026, 12, 3);
    PlannedPaymentModel payment(int id, PlannedPaymentKind kind, int day,
            {bool archived = false}) =>
        PlannedPaymentModel(
          id: id,
          name: 'P$id',
          kind: kind,
          expectedAmount: 100,
          currency: 'RUB',
          interval: kind == PlannedPaymentKind.recurring
              ? const BillingInterval(
                  count: 1, unit: BillingIntervalUnit.months)
              : null,
          nextDueDate: DateTime(2026, 12, day),
          isArchived: archived,
        );
    final overview = buildPaymentsOverview(
      subscriptions: const [],
      payments: [
        payment(1, PlannedPaymentKind.recurring, 20),
        payment(2, PlannedPaymentKind.recurring, 5),
        payment(3, PlannedPaymentKind.oneOff, 1),
        payment(4, PlannedPaymentKind.oneOff, 9, archived: true),
      ],
      today: today,
      history: false,
    );

    expect(overview.keys, PaymentsSection.values);
    expect(overview[PaymentsSection.subscriptions], isEmpty);
    expect(
        [for (final e in overview[PaymentsSection.recurring]!) e.id], [2, 1]);
    expect([for (final e in overview[PaymentsSection.oneOff]!) e.id], [3]);
    expect(overview[PaymentsSection.oneOff]!.single.overdue, isTrue);
  });

  testWidgets('payment details show overdue state and mark-paid action',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(375, 900));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();

    await tester.pumpWidget(_app(
      provider,
      PlannedPaymentDetails(payment: provider.plannedPayments.first),
    ));
    await tester.pumpAndSettle();

    expect(find.byKey(const ValueKey('payment-due-status')), findsOneWidget);
    expect(find.text('Просрочено на 2 дн.'), findsOneWidget);
    expect(find.byKey(const ValueKey('payment-mark-paid')), findsOneWidget);
    expect(find.text('За 1 день'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('payment editor defaults to a day-before reminder',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(360, 1400));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();

    await tester.pumpWidget(_app(
      provider,
      const PlannedPaymentEditScreen(kind: PlannedPaymentKind.recurring),
    ));
    await tester.pumpAndSettle();

    final chip = tester.widget<FilterChip>(
      find.byKey(const ValueKey('reminder-day-1')),
    );
    expect(chip.selected, isTrue);
    expect(find.text('Периодичность'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('subscription editor keeps and saves edited reminder days',
      (tester) async {
    await tester.binding.setSurfaceSize(const Size(400, 1600));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    final provider = _providerWithPayments();
    final existing = SubscriptionModel(
      id: 1,
      name: 'Облако',
      kind: SubscriptionKind.subscription,
      expectedAmount: 299,
      currency: 'RUB',
      cardId: 3,
      billingInterval:
          const BillingInterval(count: 1, unit: BillingIntervalUnit.months),
      nextPaymentDate: DateTime(2027, 1, 10),
      reminderDays: const [3],
    );
    provider.subscriptions = [existing];

    await tester.pumpWidget(_app(
      provider,
      SubscriptionEditScreen(existing: existing),
    ));
    await tester.pumpAndSettle();

    bool selected(int days) => tester
        .widget<FilterChip>(find.byKey(ValueKey('reminder-day-$days')))
        .selected;
    expect(selected(3), isTrue);
    expect(selected(7), isFalse);

    await tester.tap(find.byKey(const ValueKey('reminder-day-0')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Сохранить'));
    await tester.pumpAndSettle();

    expect(provider.savedSubscriptions.single.reminderDays, [3, 0]);
  });
}

Widget _app(DataProvider provider, Widget home) => ChangeNotifierProvider.value(
      value: provider,
      child: MaterialApp(theme: CashFlowTheme.light(), home: home),
    );

_TestDataProvider _providerWithPayments() {
  final provider = _TestDataProvider();
  provider.cards = [CardModel(id: 3, lastFourDigits: '1234')];
  final today = provider.businessToday;
  provider.subscriptions = [
    SubscriptionModel(
      id: 1,
      name: 'Облако',
      kind: SubscriptionKind.subscription,
      expectedAmount: 299,
      currency: 'RUB',
      cardId: 3,
      billingInterval:
          const BillingInterval(count: 1, unit: BillingIntervalUnit.months),
      nextPaymentDate: DateTime(today.year, today.month, today.day + 10),
    ),
  ];
  provider.plannedPayments = [
    PlannedPaymentModel(
      id: 5,
      name: 'Детский сад',
      kind: PlannedPaymentKind.recurring,
      expectedAmount: 8500,
      currency: 'RUB',
      interval:
          const BillingInterval(count: 1, unit: BillingIntervalUnit.months),
      nextDueDate: DateTime(today.year, today.month, today.day - 2),
    ),
    PlannedPaymentModel(
      id: 6,
      name: 'Страховка',
      kind: PlannedPaymentKind.oneOff,
      expectedAmount: 12000,
      currency: 'RUB',
      cardId: 3,
      nextDueDate: DateTime(today.year, today.month, today.day + 1),
      reminderDays: const [],
    ),
  ];
  return provider;
}

class _TestDataProvider extends DataProvider {
  _TestDataProvider()
      : super(
          mccCacheStore: isolatedMccCache(),
          reminderNotificationService: FakeReminders(),
        );

  final savedSubscriptions = <SubscriptionModel>[];
  final savedPayments = <PlannedPaymentModel>[];

  @override
  Future<SubscriptionModel> fetchSubscription(int id) async =>
      subscriptions.firstWhere((item) => item.id == id);

  @override
  Future<PlannedPaymentModel> fetchPlannedPayment(int id) async =>
      plannedPayments.firstWhere((item) => item.id == id);

  @override
  Future<SubscriptionModel> updateSubscription(
    SubscriptionModel subscription,
  ) async {
    savedSubscriptions.add(subscription);
    subscriptions = [
      for (final item in subscriptions)
        item.id == subscription.id ? subscription : item,
    ];
    notifyListeners();
    return subscription;
  }

  @override
  Future<PlannedPaymentModel> updatePlannedPayment(
    PlannedPaymentModel payment,
  ) async {
    savedPayments.add(payment);
    plannedPayments = [
      for (final item in plannedPayments)
        item.id == payment.id ? payment : item,
    ];
    notifyListeners();
    return payment;
  }
}

String? _reminderText(WidgetTester tester, String key) => tester
    .widget<Text>(find.descendant(
      of: find.byKey(ValueKey('payments-reminder-$key')),
      matching: find.byType(Text),
    ))
    .data;

String _date(DateTime value) => '${value.day.toString().padLeft(2, '0')}.'
    '${value.month.toString().padLeft(2, '0')}.${value.year}';

Future<void> _showList(WidgetTester tester) async {
  await tester.tap(find.byKey(const ValueKey('payments-mode-list')));
  await tester.pumpAndSettle();
}
