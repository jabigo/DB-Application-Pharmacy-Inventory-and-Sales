import calendar
import os
from contextlib import contextmanager
from datetime import date, datetime

import mysql.connector
from flask import Flask, abort, flash, redirect, render_template, request, url_for
from mysql.connector import Error

# templates/ sits at the top of the repo, next to src/
app = Flask(__name__, template_folder="../templates")
app.secret_key = "change-me"  # needed for flash messages

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "user": os.getenv("DB_USER", "root"),
    "password": os.getenv("DB_PASSWORD", ""),# follow your own sql setup
    "database": os.getenv("DB_NAME", "pharmacyDb"),
}

# must match the paymentMethod ENUM in SalesTransaction
PAYMENT_METHODS = ["Cash", "GCash", "Maya", "Credit Card", "Debit Card"]

# a medicine is "low stock" when its usable (unexpired) stock is at or below this
LOW_STOCK_LEVEL = 50

# usable stock per medicine: only batches that have not expired are counted
MEDICINE_STOCK = """SELECT m.medicineId, m.medicineName, m.genericName, m.dosage, m.unitPrice,
                           m.prescriptionRequired,
                           COALESCE(SUM(CASE WHEN b.expirationDate > CURDATE()
                                             THEN b.quantityRemaining END), 0) AS stock
                    FROM Medicine m
                    LEFT JOIN InventoryBatch b ON b.medicineId = m.medicineId"""
MEDICINE_GROUP = """GROUP BY m.medicineId, m.medicineName, m.genericName, m.dosage,
                             m.unitPrice, m.prescriptionRequired"""

# one row per sale with its item count and total
SALE_TOTALS = """SELECT t.transactionId, t.transactionDatetime, t.paymentMethod,
                        COUNT(i.transactionItemId) AS itemCount,
                        COALESCE(SUM(i.quantitySold * i.unitPrice), 0) AS total
                 FROM SalesTransaction t
                 LEFT JOIN SalesTransactionItem i ON i.transactionId = t.transactionId
                 GROUP BY t.transactionId, t.transactionDatetime, t.paymentMethod"""


def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


def friendly(e):
    # Turns mysql error codes into readable messages
    messages = {
        1451: "This record can't be deleted because other records (batches, orders, or sales) still use it.",
        1452: "A selected value doesn't exist. Check the supplier, medicine, order, or batch.",
        1062: "That value already exists, and it must be unique.",
        3819: "A value isn't allowed. Check that prices and quantities are above zero and the dates make sense.",
        4025: "A value isn't allowed. Check that prices and quantities are above zero and the dates make sense.",
    }
    return messages.get(e.errno, e.msg)


def query(sql, params=()):
    """Run a SELECT and return a list of dicts."""
    conn = get_conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


def run(sql, params, ok_msg, back_to):
    """Run an INSERT/UPDATE, flash the result, and redirect."""
    conn = get_conn()
    try:
        conn.cursor().execute(sql, params)
        conn.commit()
        flash(ok_msg, "success")
    except Error as e:
        flash(friendly(e), "danger")
    finally:
        conn.close()
    return redirect(url_for(back_to))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/medicines")
def medicines():
    f = request.args
    stock = f.get("stock") or None
    prescription = f.get("prescription") or None
    expiryFrom = f.get("expiryFrom") or None
    expiryTo = f.get("expiryTo") or None

    where, whereParams, having, havingParams = [], [], [], []
    if prescription in ("0", "1"):
        where.append("m.prescriptionRequired = %s")
        whereParams.append(int(prescription))
    if expiryFrom or expiryTo:
        # medicines that have a batch with stock left expiring inside the range
        cond = ["x.medicineId = m.medicineId", "x.quantityRemaining > 0"]
        if expiryFrom:
            cond.append("x.expirationDate >= %s")
            whereParams.append(expiryFrom)
        if expiryTo:
            cond.append("x.expirationDate <= %s")
            whereParams.append(expiryTo)
        where.append("EXISTS (SELECT 1 FROM InventoryBatch x WHERE " + " AND ".join(cond) + ")")
    if stock == "out":
        having.append("stock = 0")
    elif stock == "low":
        having.append("stock > 0 AND stock <= %s")
        havingParams.append(LOW_STOCK_LEVEL)
    elif stock == "in":
        having.append("stock > %s")
        havingParams.append(LOW_STOCK_LEVEL)

    sql = MEDICINE_STOCK
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " " + MEDICINE_GROUP
    if having:
        sql += " HAVING " + " AND ".join(having)
    sql += " ORDER BY m.medicineName"

    rows = query(sql, tuple(whereParams + havingParams))
    return render_template(
        "medicines.html", medicines=rows, lowLevel=LOW_STOCK_LEVEL,
        stock=stock, prescription=prescription, expiryFrom=expiryFrom, expiryTo=expiryTo,
    )


@app.route("/medicines/add", methods=["POST"])
def add_medicine():
    f = request.form
    return run(
        """INSERT INTO Medicine (medicineName, genericName, dosage, unitPrice, prescriptionRequired)
           VALUES (%s, %s, %s, %s, %s)""",
        (f["medicineName"], f["genericName"], f["dosage"], f["unitPrice"],
         1 if f.get("prescriptionRequired") else 0),
        "Medicine added.",
        "medicines",
    )


@app.route("/medicines/<int:medicineId>")
def viewMedicine(medicineId):
    rows = query(MEDICINE_STOCK + " WHERE m.medicineId = %s " + MEDICINE_GROUP, (medicineId,))
    if not rows:
        abort(404)
    batches = query(
        """SELECT batchId, batchNumber, dateReceived, quantityReceived, quantityRemaining,
                  unitCost, expirationDate,
                  CASE WHEN expirationDate <= CURDATE() THEN 'Expired' ELSE 'Valid' END AS status
           FROM InventoryBatch
           WHERE medicineId = %s
           ORDER BY expirationDate""",
        (medicineId,),
    )
    return render_template("medicine_view.html", medicine=rows[0], batches=batches, lowLevel=LOW_STOCK_LEVEL)


@app.route("/medicines/<int:medicineId>/edit")
def editMedicine(medicineId):
    rows = query("SELECT * FROM Medicine WHERE medicineId = %s", (medicineId,))
    if not rows:
        abort(404)
    return render_template("medicine_edit.html", medicine=rows[0])


@app.route("/medicines/<int:medicineId>/update", methods=["POST"])
def updateMedicine(medicineId):
    f = request.form
    return run(
        """UPDATE Medicine
           SET medicineName = %s, genericName = %s, dosage = %s, unitPrice = %s, prescriptionRequired = %s
           WHERE medicineId = %s""",
        (f["medicineName"], f["genericName"], f["dosage"], f["unitPrice"],
         1 if f.get("prescriptionRequired") else 0, medicineId),
        "Medicine updated.",
        "medicines",
    )


@app.route("/medicines/<int:medicineId>/delete", methods=["POST"])
def deleteMedicine(medicineId):
    return run(
        "DELETE FROM Medicine WHERE medicineId = %s", (medicineId,),
        "Medicine deleted.", "medicines",
    )


def sell_fefo(cur, medicine_id, quantity, payment):
    """Sell from the earliest-expiring batches first. A sale spanning several batches is
    recorded as one sale item per batch, and each batch's stock is reduced."""
    cur.execute("SELECT unitPrice FROM Medicine WHERE medicineId = %s", (medicine_id,))
    med = cur.fetchone()
    if not med:
        raise SaleError("Choose a medicine.")
    cur.execute(
        """SELECT batchId, quantityRemaining FROM InventoryBatch
           WHERE medicineId = %s AND quantityRemaining > 0 AND expirationDate > CURDATE()
           ORDER BY expirationDate, batchId
           FOR UPDATE""",
        (medicine_id,),
    )
    batches = cur.fetchall()
    if sum(b["quantityRemaining"] for b in batches) < quantity:
        raise SaleError("Not enough unexpired stock for that quantity.")
    cur.execute(
        "INSERT INTO SalesTransaction (transactionDatetime, paymentMethod) VALUES (NOW(), %s)",
        (payment,),
    )
    sale_id = cur.lastrowid
    left = quantity
    for b in batches:
        take = min(left, b["quantityRemaining"])
        cur.execute(
            """INSERT INTO SalesTransactionItem (transactionId, medicineId, batchId, quantitySold, unitPrice)
               VALUES (%s, %s, %s, %s, %s)""",
            (sale_id, medicine_id, b["batchId"], take, med["unitPrice"]),
        )
        cur.execute(
            "UPDATE InventoryBatch SET quantityRemaining = quantityRemaining - %s WHERE batchId = %s",
            (take, b["batchId"]),
        )
        left -= take
        if left == 0:
            break
    return sale_id


@app.route("/sales/new", methods=["GET", "POST"])
def new_sale():
    if request.method == "POST":
        try:
            medicine_id = int(request.form["medicineId"])
            quantity = to_int(request.form["quantity"], "Quantity")
            with transaction() as cur:
                sale_id = sell_fefo(cur, medicine_id, quantity, request.form["paymentMethod"])
            flash(f"Sale #{sale_id} recorded.", "success")
        except (Error, SaleError, ValueError) as e:
            flash(err_text(e), "danger")
        return redirect(url_for("new_sale"))

    meds = query(
        "SELECT medicineId, medicineName, dosage, unitPrice, prescriptionRequired "
        "FROM Medicine ORDER BY medicineName"
    )
    return render_template("new_sale.html", medicines=meds, payment_methods=PAYMENT_METHODS)

@app.route("/suppliers")
def suppliers():
    city = request.args.get("city") or None
    rows = query(
        """SELECT supplierId, supplierName, contactPerson, contactNumber, streetAddress, city
           FROM Supplier
           WHERE (%s IS NULL OR city = %s)
           ORDER BY supplierName""",
        (city, city),
    )
    cities = query("SELECT DISTINCT city FROM Supplier ORDER BY city")
    return render_template("suppliers.html", suppliers=rows, cities=cities, city=city)


@app.route("/suppliers/add", methods=["POST"])
def addSupplier():
    f = request.form
    return run(
        """INSERT INTO Supplier (supplierName, contactPerson, contactNumber, streetAddress, city)
           VALUES (%s, %s, %s, %s, %s)""",
        (f["supplierName"], f["contactPerson"], f["contactNumber"], f["streetAddress"], f["city"]),
        "Supplier added.",
        "suppliers",
    )


@app.route("/suppliers/<int:supplierId>")
def viewSupplier(supplierId):
    rows = query("SELECT * FROM Supplier WHERE supplierId = %s", (supplierId,))
    if not rows:
        abort(404)
    orders = query(
        """SELECT orderId, orderDate, expectedDeliveryDate, dateReceived, status
           FROM PurchaseOrder
           WHERE supplierId = %s
           ORDER BY orderDate DESC""",
        (supplierId,),
    )
    return render_template("supplier_view.html", supplier=rows[0], orders=orders)


@app.route("/suppliers/<int:supplierId>/edit")
def editSupplier(supplierId):
    rows = query("SELECT * FROM Supplier WHERE supplierId = %s", (supplierId,))
    if not rows:
        abort(404)
    return render_template("supplier_edit.html", supplier=rows[0])


@app.route("/suppliers/<int:supplierId>/update", methods=["POST"])
def updateSupplier(supplierId):
    f = request.form
    return run(
        """UPDATE Supplier
           SET supplierName = %s, contactPerson = %s, contactNumber = %s, streetAddress = %s, city = %s
           WHERE supplierId = %s""",
        (f["supplierName"], f["contactPerson"], f["contactNumber"], f["streetAddress"], f["city"], supplierId),
        "Supplier updated.",
        "suppliers",
    )


@app.route("/suppliers/<int:supplierId>/delete", methods=["POST"])
def deleteSupplier(supplierId):
    return run(
        "DELETE FROM Supplier WHERE supplierId = %s", (supplierId,),
        "Supplier deleted.", "suppliers",
    )

@app.route("/purchase-orders")
def purchaseOrders():
    f = request.args
    status = f.get("status") or None
    supplierId = f.get("supplierId") or None
    dateFrom = f.get("dateFrom") or None
    dateTo = f.get("dateTo") or None
    # a blank filter becomes None (NULL), and (NULL IS NULL OR ...) matches everything
    orders = query(
        """SELECT po.orderId, po.supplierId, s.supplierName, po.orderDate, po.expectedDeliveryDate,
                  po.dateReceived, po.status,
                  COUNT(poi.orderItemId) AS itemCount,
                  COALESCE(SUM(poi.totalCost), 0) AS totalCost
           FROM PurchaseOrder po
           JOIN Supplier s ON s.supplierId = po.supplierId
           LEFT JOIN PurchaseOrderItem poi ON poi.orderId = po.orderId
           WHERE (%s IS NULL OR po.status = %s)
             AND (%s IS NULL OR po.supplierId = %s)
             AND (%s IS NULL OR po.orderDate >= %s)
             AND (%s IS NULL OR po.orderDate <= %s)
           GROUP BY po.orderId, po.supplierId, s.supplierName, po.orderDate,
                    po.expectedDeliveryDate, po.dateReceived, po.status
           ORDER BY po.orderDate DESC, po.orderId DESC""",
        (status, status, supplierId, supplierId, dateFrom, dateFrom, dateTo, dateTo),
    )
    suppliers = query("SELECT supplierId, supplierName FROM Supplier ORDER BY supplierName")
    return render_template(
        "purchase_orders.html", orders=orders, suppliers=suppliers, today=date.today(),
        status=status, supplierId=supplierId, dateFrom=dateFrom, dateTo=dateTo,
    )


@app.route("/purchase-orders/add", methods=["POST"])
def addPurchaseOrder():
    f = request.form
    return run(
        """INSERT INTO PurchaseOrder (supplierId, orderDate, expectedDeliveryDate, dateReceived, status)
           VALUES (%s, %s, %s, %s, %s)""",
        (f["supplierId"], date.today(), f["expectedDeliveryDate"],
         f["dateReceived"] or None, f["status"]),
        "Purchase order added.",
        "purchaseOrders",
    )


@app.route("/purchase-orders/<int:orderId>")
def viewPurchaseOrder(orderId):
    rows = query(
        """SELECT po.orderId, po.supplierId, s.supplierName, po.orderDate,
                  po.expectedDeliveryDate, po.dateReceived, po.status
           FROM PurchaseOrder po
           JOIN Supplier s ON s.supplierId = po.supplierId
           WHERE po.orderId = %s""",
        (orderId,),
    )
    if not rows:
        abort(404)
    items = query(
        """SELECT poi.orderItemId, m.medicineName, m.dosage,
                  poi.quantityOrdered, poi.unitCost, poi.totalCost
           FROM PurchaseOrderItem poi
           JOIN Medicine m ON m.medicineId = poi.medicineId
           WHERE poi.orderId = %s
           ORDER BY m.medicineName""",
        (orderId,),
    )
    medicines = query("SELECT medicineId, medicineName, dosage FROM Medicine ORDER BY medicineName")
    return render_template("purchase_order.html", order=rows[0], items=items, medicines=medicines)


@app.route("/purchase-orders/<int:orderId>/edit")
def editPurchaseOrder(orderId):
    rows = query("SELECT * FROM PurchaseOrder WHERE orderId = %s", (orderId,))
    if not rows:
        abort(404)
    suppliers = query("SELECT supplierId, supplierName FROM Supplier ORDER BY supplierName")
    return render_template("purchase_order_edit.html", order=rows[0], suppliers=suppliers)


@app.route("/purchase-orders/<int:orderId>/update", methods=["POST"])
def updatePurchaseOrder(orderId):
    f = request.form
    return run(
        """UPDATE PurchaseOrder
           SET supplierId = %s, orderDate = %s, expectedDeliveryDate = %s, dateReceived = %s, status = %s
           WHERE orderId = %s""",
        (f["supplierId"], f["orderDate"], f["expectedDeliveryDate"],
         f["dateReceived"] or None, f["status"], orderId),
        "Purchase order updated.",
        "purchaseOrders",
    )


@app.route("/purchase-orders/<int:orderId>/delete", methods=["POST"])
def deletePurchaseOrder(orderId):
    # the order's items are deleted with it (ON DELETE CASCADE)
    return run(
        "DELETE FROM PurchaseOrder WHERE orderId = %s", (orderId,),
        "Purchase order deleted.", "purchaseOrders",
    )


@app.route("/purchase-order-items")
def purchaseOrderItems():
    f = request.args
    medicineId = f.get("medicineId") or None
    orderId = f.get("orderId") or None
    items = query(
        """SELECT poi.orderItemId, poi.orderId, poi.medicineId, m.medicineName, m.dosage,
                  poi.quantityOrdered, poi.unitCost, poi.totalCost
           FROM PurchaseOrderItem poi
           JOIN Medicine m ON m.medicineId = poi.medicineId
           WHERE (%s IS NULL OR poi.medicineId = %s)
             AND (%s IS NULL OR poi.orderId = %s)
           ORDER BY poi.orderId DESC, m.medicineName""",
        (medicineId, medicineId, orderId, orderId),
    )
    medicines = query("SELECT medicineId, medicineName, dosage FROM Medicine ORDER BY medicineName")
    orders = query("SELECT orderId, orderDate, status FROM PurchaseOrder ORDER BY orderId DESC")
    return render_template(
        "purchase_order_items.html", items=items, medicines=medicines, orders=orders,
        medicineId=medicineId, orderId=orderId,
    )


@app.route("/purchase-order-items/add", methods=["POST"])
def addPurchaseOrderItem():
    f = request.form
    response = run(
        """INSERT INTO PurchaseOrderItem (orderId, medicineId, quantityOrdered, unitCost)
           VALUES (%s, %s, %s, %s)""",
        (f["orderId"], f["medicineId"], f["quantityOrdered"], f["unitCost"]),
        "Item added.",
        "purchaseOrderItems",
    )
    if f.get("back") == "order":
        return redirect(url_for("viewPurchaseOrder", orderId=f["orderId"]))
    if f.get("stayOnOrder"):
        return redirect(url_for("purchaseOrderItems", orderId=f["orderId"]))
    return response


@app.route("/purchase-order-items/<int:orderItemId>/edit")
def editPurchaseOrderItem(orderItemId):
    rows = query("SELECT * FROM PurchaseOrderItem WHERE orderItemId = %s", (orderItemId,))
    if not rows:
        abort(404)
    medicines = query("SELECT medicineId, medicineName, dosage FROM Medicine ORDER BY medicineName")
    return render_template("purchase_order_item_edit.html", item=rows[0], medicines=medicines)


@app.route("/purchase-order-items/<int:orderItemId>/update", methods=["POST"])
def updatePurchaseOrderItem(orderItemId):
    f = request.form
    return run(
        """UPDATE PurchaseOrderItem SET medicineId = %s, quantityOrdered = %s, unitCost = %s
           WHERE orderItemId = %s""",
        (f["medicineId"], f["quantityOrdered"], f["unitCost"], orderItemId),
        "Item updated.",
        "purchaseOrderItems",
    )


@app.route("/purchase-order-items/<int:orderItemId>/delete", methods=["POST"])
def deletePurchaseOrderItem(orderItemId):
    return run(
        "DELETE FROM PurchaseOrderItem WHERE orderItemId = %s", (orderItemId,),
        "Item deleted.", "purchaseOrderItems",
    )

@app.route("/reports/supplier-restocking")
def restockingReport():
    years = [
        r["year"]
        for r in query(
            "SELECT DISTINCT YEAR(dateReceived) AS year FROM PurchaseOrder "
            "WHERE status = 'Received' ORDER BY year DESC"
        )
    ]
    year = request.args.get("year", type=int)
    rows, totals = None, None

    if year is not None:
        if year not in years:
            flash("Choose a year from the list.", "danger")
        else:
            rows = query(
                """SELECT s.supplierId, s.supplierName,
                          COUNT(DISTINCT po.orderId) AS ordersReceived,
                          COALESCE(SUM(poi.quantityOrdered), 0) AS totalQuantity,
                          COALESCE(SUM(poi.totalCost), 0) AS totalCost
                   FROM Supplier s
                   LEFT JOIN PurchaseOrder po
                          ON po.supplierId = s.supplierId
                         AND po.status = 'Received'
                         AND YEAR(po.dateReceived) = %s
                   LEFT JOIN PurchaseOrderItem poi ON poi.orderId = po.orderId
                   GROUP BY s.supplierId, s.supplierName
                   ORDER BY totalCost DESC, s.supplierName""",
                (year,),
            )
            totals = {
                "ordersReceived": sum(r["ordersReceived"] for r in rows),
                "totalQuantity": sum(r["totalQuantity"] for r in rows),
                "totalCost": sum(r["totalCost"] for r in rows),
            }

    return render_template(
        "restocking_report.html", years=years, year=year, rows=rows, totals=totals
    )

@app.route("/reports/profit-margin")
def profitMargin():
    month = request.args.get("month", date.today().month, type=int)
    year = request.args.get("year", date.today().year, type=int)
    rows = query(
        """SELECT m.medicineName, m.dosage,
                  SUM(sti.quantitySold) AS unitsSold,
                  SUM(sti.quantitySold * sti.unitPrice) AS revenue,
                  SUM(sti.quantitySold * ib.unitCost) AS cost,
                  SUM(sti.quantitySold * sti.unitPrice) - SUM(sti.quantitySold * ib.unitCost) AS profit
           FROM SalesTransactionItem sti
           JOIN SalesTransaction st ON st.transactionId = sti.transactionId
           JOIN InventoryBatch ib ON ib.batchId = sti.batchId
           JOIN Medicine m ON m.medicineId = sti.medicineId
           WHERE MONTH(st.transactionDatetime) = %s AND YEAR(st.transactionDatetime) = %s
           GROUP BY m.medicineId, m.medicineName, m.dosage
           ORDER BY profit DESC""",
        (month, year),
    )
    return render_template("profit_margin.html", rows=rows, month=month, year=year)

class SaleError(Exception):
    """A business-rule problem to show the user as a flash message."""


@contextmanager
def transaction():
    """One DB transaction: commits on success, rolls back on any error."""
    conn = get_conn()
    try:
        conn.start_transaction()
        cur = conn.cursor(dictionary=True)
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def err_text(e):
    return friendly(e) if isinstance(e, Error) else str(e)


def to_sql_datetime(value):
    """'2026-11-30T20:15' (datetime-local input) -> '2026-11-30 20:15:00'."""
    if not value:
        raise SaleError("Date and time is required.")
    return value.replace("T", " ")[:16] + ":00"


def to_int(value, label):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise SaleError(f"{label} must be a whole number.")
    if n < 1:
        raise SaleError(f"{label} must be at least 1.")
    return n


def sellable_batches():
    """Unexpired batches that still have stock, for the 'add item' dropdowns."""
    return query(
        """SELECT b.batchId, b.batchNumber, b.expirationDate, b.quantityRemaining,
                  m.medicineName, m.dosage, m.unitPrice
           FROM InventoryBatch b
           JOIN Medicine m ON m.medicineId = b.medicineId
           WHERE b.quantityRemaining > 0 AND b.expirationDate > CURDATE()
           ORDER BY m.medicineName, b.expirationDate"""
    )

@app.route("/sales")
def salesList():
    f = request.args
    dateFrom = f.get("dateFrom") or None
    dateTo = f.get("dateTo") or None
    qtyMin = f.get("qtyMin", type=int)
    qtyMax = f.get("qtyMax", type=int)

    where, params = [], []
    if dateFrom:
        where.append("DATE(v.transactionDatetime) >= %s")
        params.append(dateFrom)
    if dateTo:
        where.append("DATE(v.transactionDatetime) <= %s")
        params.append(dateTo)
    if qtyMin is not None or qtyMax is not None:
        # a transaction matches if at least one of its items is within the quantity range
        cond = ["i.transactionId = v.transactionId"]
        if qtyMin is not None:
            cond.append("i.quantitySold >= %s")
            params.append(qtyMin)
        if qtyMax is not None:
            cond.append("i.quantitySold <= %s")
            params.append(qtyMax)
        where.append("EXISTS (SELECT 1 FROM SalesTransactionItem i WHERE " + " AND ".join(cond) + ")")

    sql = "SELECT v.* FROM (" + SALE_TOTALS + ") v"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY v.transactionDatetime DESC, v.transactionId DESC"

    rows = query(sql, tuple(params))
    return render_template(
        "sales.html", sales=rows, payment_methods=PAYMENT_METHODS,
        now=datetime.now().strftime("%Y-%m-%dT%H:%M"),
        dateFrom=dateFrom, dateTo=dateTo, qtyMin=qtyMin, qtyMax=qtyMax,
    )


@app.route("/sales/add", methods=["POST"])
def addSale():
    f = request.form
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO SalesTransaction (transactionDatetime, paymentMethod) VALUES (%s, %s)",
            (to_sql_datetime(f.get("transactionDatetime")), f["paymentMethod"]),
        )
        conn.commit()
        flash("Transaction created. Add its items below.", "success")
        return redirect(url_for("viewSale", saleId=cur.lastrowid))
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
        return redirect(url_for("salesList"))
    finally:
        conn.close()


@app.route("/sales/<int:saleId>")
def viewSale(saleId):
    rows = query("SELECT v.* FROM (" + SALE_TOTALS + ") v WHERE v.transactionId = %s", (saleId,))
    if not rows:
        abort(404)
    items = query(
        """SELECT i.transactionItemId, i.medicineId, i.batchId, m.medicineName, m.dosage,
                  b.batchNumber, i.quantitySold, i.unitPrice, i.quantitySold * i.unitPrice AS lineTotal
           FROM SalesTransactionItem i
           JOIN Medicine m ON m.medicineId = i.medicineId
           JOIN InventoryBatch b ON b.batchId = i.batchId
           WHERE i.transactionId = %s
           ORDER BY i.transactionItemId""",
        (saleId,),
    )
    return render_template("sale_view.html", sale=rows[0], items=items, batches=sellable_batches())


@app.route("/sales/<int:saleId>/edit")
def editSale(saleId):
    rows = query("SELECT * FROM SalesTransaction WHERE transactionId = %s", (saleId,))
    if not rows:
        abort(404)
    sale = rows[0]
    return render_template(
        "sale_edit.html", sale=sale, payment_methods=PAYMENT_METHODS,
        dtValue=sale["transactionDatetime"].strftime("%Y-%m-%dT%H:%M"),
    )


@app.route("/sales/<int:saleId>/update", methods=["POST"])
def updateSale(saleId):
    f = request.form
    try:
        dt = to_sql_datetime(f.get("transactionDatetime"))
    except SaleError as e:
        flash(str(e), "danger")
        return redirect(url_for("editSale", saleId=saleId))
    return run(
        "UPDATE SalesTransaction SET transactionDatetime = %s, paymentMethod = %s WHERE transactionId = %s",
        (dt, f["paymentMethod"], saleId),
        "Transaction updated.",
        "salesList",
    )


@app.route("/sales/<int:saleId>/delete", methods=["POST"])
def deleteSale(saleId):
    try:
        with transaction() as cur:
            # put the sold quantities back into their batches, then delete (items cascade)
            cur.execute(
                """UPDATE InventoryBatch b
                   JOIN SalesTransactionItem i ON i.batchId = b.batchId
                   SET b.quantityRemaining = b.quantityRemaining + i.quantitySold
                   WHERE i.transactionId = %s""",
                (saleId,),
            )
            cur.execute("DELETE FROM SalesTransaction WHERE transactionId = %s", (saleId,))
        flash("Transaction deleted and its stock returned to the batches.", "success")
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
    return redirect(url_for("salesList"))

def after_item(transactionId, back):
    if back == "sale":
        return redirect(url_for("viewSale", saleId=transactionId))
    return redirect(url_for("saleItems"))


@app.route("/sale-items")
def saleItems():
    f = request.args
    transactionId = f.get("transactionId") or None
    medicineId = f.get("medicineId") or None
    batchId = f.get("batchId") or None
    items = query(
        """SELECT i.transactionItemId, i.transactionId, i.medicineId, i.batchId,
                  m.medicineName, m.dosage, b.batchNumber,
                  i.quantitySold, i.unitPrice, i.quantitySold * i.unitPrice AS lineTotal
           FROM SalesTransactionItem i
           JOIN Medicine m ON m.medicineId = i.medicineId
           JOIN InventoryBatch b ON b.batchId = i.batchId
           WHERE (%s IS NULL OR i.transactionId = %s)
             AND (%s IS NULL OR i.medicineId = %s)
             AND (%s IS NULL OR i.batchId = %s)
           ORDER BY i.transactionId DESC, i.transactionItemId""",
        (transactionId, transactionId, medicineId, medicineId, batchId, batchId),
    )
    transactions = query(
        "SELECT transactionId, transactionDatetime FROM SalesTransaction ORDER BY transactionId DESC"
    )
    medicines = query("SELECT medicineId, medicineName, dosage FROM Medicine ORDER BY medicineName")
    allBatches = query(
        """SELECT b.batchId, b.batchNumber, m.medicineName
           FROM InventoryBatch b JOIN Medicine m ON m.medicineId = b.medicineId
           ORDER BY b.batchNumber"""
    )
    return render_template(
        "sale_items.html", items=items, transactions=transactions, medicines=medicines,
        allBatches=allBatches, batches=sellable_batches(),
        transactionId=transactionId, medicineId=medicineId, batchId=batchId,
    )


@app.route("/sale-items/add", methods=["POST"])
def addSaleItem():
    f = request.form
    back = f.get("back", "items")
    transactionId = f.get("transactionId")
    try:
        qty = to_int(f.get("quantitySold"), "Quantity")
        with transaction() as cur:
            cur.execute(
                """SELECT b.medicineId, b.expirationDate, b.quantityRemaining, m.unitPrice
                   FROM InventoryBatch b JOIN Medicine m ON m.medicineId = b.medicineId
                   WHERE b.batchId = %s FOR UPDATE""",
                (f.get("batchId"),),
            )
            batch = cur.fetchone()
            if not batch:
                raise SaleError("Choose a batch.")
            if batch["expirationDate"] <= date.today():
                raise SaleError("Cannot sell from an expired batch.")
            if batch["quantityRemaining"] < qty:
                raise SaleError("Not enough stock left in that batch.")
            cur.execute(
                "SELECT 1 FROM SalesTransactionItem WHERE transactionId = %s AND batchId = %s",
                (transactionId, f["batchId"]),
            )
            if cur.fetchone():
                raise SaleError("That batch is already on this sale. Edit its quantity instead.")
            price = f.get("unitPrice") or batch["unitPrice"]
            cur.execute(
                """INSERT INTO SalesTransactionItem (transactionId, medicineId, batchId, quantitySold, unitPrice)
                   VALUES (%s, %s, %s, %s, %s)""",
                (transactionId, batch["medicineId"], f["batchId"], qty, price),
            )
            cur.execute(
                "UPDATE InventoryBatch SET quantityRemaining = quantityRemaining - %s WHERE batchId = %s",
                (qty, f["batchId"]),
            )
        flash("Item added; batch stock updated.", "success")
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
    return after_item(transactionId, back)


@app.route("/sale-items/<int:itemId>/edit")
def editSaleItem(itemId):
    rows = query(
        """SELECT i.*, m.medicineName, m.dosage, b.batchNumber, b.expirationDate
           FROM SalesTransactionItem i
           JOIN Medicine m ON m.medicineId = i.medicineId
           JOIN InventoryBatch b ON b.batchId = i.batchId
           WHERE i.transactionItemId = %s""",
        (itemId,),
    )
    if not rows:
        abort(404)
    return render_template("sale_item_edit.html", item=rows[0])


@app.route("/sale-items/<int:itemId>/update", methods=["POST"])
def updateSaleItem(itemId):
    f = request.form
    transactionId = None
    try:
        newQty = to_int(f.get("quantitySold"), "Quantity")
        price = f.get("unitPrice")
        if not price or float(price) <= 0:
            raise SaleError("Unit price must be greater than 0.")
        with transaction() as cur:
            cur.execute(
                "SELECT transactionId, batchId, quantitySold FROM SalesTransactionItem "
                "WHERE transactionItemId = %s FOR UPDATE", (itemId,))
            old = cur.fetchone()
            if not old:
                raise SaleError("Item not found.")
            transactionId = old["transactionId"]
            delta = newQty - old["quantitySold"]
            if delta:
                cur.execute(
                    "SELECT expirationDate, quantityRemaining FROM InventoryBatch "
                    "WHERE batchId = %s FOR UPDATE", (old["batchId"],))
                b = cur.fetchone()
                if delta > 0 and b["expirationDate"] <= date.today():
                    raise SaleError("Cannot sell more from an expired batch.")
                if delta > 0 and b["quantityRemaining"] < delta:
                    raise SaleError("Not enough stock left in that batch.")
                cur.execute(
                    "UPDATE InventoryBatch SET quantityRemaining = quantityRemaining - %s WHERE batchId = %s",
                    (delta, old["batchId"]))
            cur.execute(
                "UPDATE SalesTransactionItem SET quantitySold = %s, unitPrice = %s WHERE transactionItemId = %s",
                (newQty, price, itemId))
        flash("Item updated; batch stock adjusted.", "success")
    except (Error, SaleError, ValueError) as e:
        flash(err_text(e), "danger")
        return redirect(url_for("editSaleItem", itemId=itemId))
    return redirect(url_for("viewSale", saleId=transactionId))


@app.route("/sale-items/<int:itemId>/delete", methods=["POST"])
def deleteSaleItem(itemId):
    back = request.form.get("back", "items")
    transactionId = None
    try:
        with transaction() as cur:
            cur.execute(
                "SELECT transactionId, batchId, quantitySold FROM SalesTransactionItem "
                "WHERE transactionItemId = %s FOR UPDATE", (itemId,))
            old = cur.fetchone()
            if not old:
                raise SaleError("Item not found.")
            transactionId = old["transactionId"]
            cur.execute(
                "UPDATE InventoryBatch SET quantityRemaining = quantityRemaining + %s WHERE batchId = %s",
                (old["quantitySold"], old["batchId"]))
            cur.execute("DELETE FROM SalesTransactionItem WHERE transactionItemId = %s", (itemId,))
        flash("Item deleted and its stock returned to the batch.", "success")
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
    return after_item(transactionId, back)

@app.route("/reports/sales-history")
def salesHistoryReport():
    years = [
        r["year"] for r in query(
            "SELECT DISTINCT YEAR(transactionDatetime) AS year FROM SalesTransaction ORDER BY year DESC")
    ]
    months = [(i, calendar.month_name[i]) for i in range(1, 13)]
    month = request.args.get("month", type=int)
    year = request.args.get("year", type=int)
    rows, totals = None, None

    if month is not None and year is not None:
        if month not in range(1, 13) or year not in years:
            flash("Choose a month and year from the lists.", "danger")
        else:
            rows = query(
                """SELECT m.medicineName, m.dosage,
                          SUM(i.quantitySold) AS totalQuantity,
                          SUM(i.quantitySold * i.unitPrice) AS totalRevenue
                   FROM SalesTransactionItem i
                   JOIN SalesTransaction t ON t.transactionId = i.transactionId
                   JOIN Medicine m ON m.medicineId = i.medicineId
                   WHERE MONTH(t.transactionDatetime) = %s AND YEAR(t.transactionDatetime) = %s
                   GROUP BY m.medicineId, m.medicineName, m.dosage
                   ORDER BY totalRevenue DESC, m.medicineName""",
                (month, year),
            )
            txnCount = query(
                """SELECT COUNT(*) AS n FROM SalesTransaction
                   WHERE MONTH(transactionDatetime) = %s AND YEAR(transactionDatetime) = %s""",
                (month, year),
            )[0]["n"]
            totals = {
                "transactions": txnCount,
                "totalQuantity": sum(r["totalQuantity"] for r in rows),
                "totalRevenue": sum(r["totalRevenue"] for r in rows),
            }

    return render_template(
        "sales_history_report.html", years=years, months=months, month=month, year=year,
        monthName=calendar.month_name[month] if month in range(1, 13) else None,
        rows=rows, totals=totals,
    )

# ---------------------------------------------------------------------------------------
# Inventory batches. A batch is created from an item of a received purchase order, and its
# quantityRemaining goes down whenever a sale item is recorded against it.
# ---------------------------------------------------------------------------------------
BATCH_SELECT = """SELECT b.batchId, b.orderItemId, b.medicineId, b.batchNumber, b.dateReceived,
                         b.quantityReceived, b.quantityRemaining, b.unitCost, b.expirationDate,
                         m.medicineName, m.dosage,
                         CASE WHEN b.quantityRemaining = 0 THEN 'Sold out'
                              WHEN b.expirationDate <= CURDATE() THEN 'Expired'
                              ELSE 'Available' END AS status
                  FROM InventoryBatch b
                  JOIN Medicine m ON m.medicineId = b.medicineId"""


@app.route("/batches")
def batches():
    f = request.args
    medicineId = f.get("medicineId") or None
    availability = f.get("availability") or None
    expiryFrom = f.get("expiryFrom") or None
    expiryTo = f.get("expiryTo") or None

    where, params = [], []
    if medicineId:
        where.append("b.medicineId = %s")
        params.append(medicineId)
    if expiryFrom:
        where.append("b.expirationDate >= %s")
        params.append(expiryFrom)
    if expiryTo:
        where.append("b.expirationDate <= %s")
        params.append(expiryTo)
    if availability == "available":
        where.append("b.quantityRemaining > 0 AND b.expirationDate > CURDATE()")
    elif availability == "soldout":
        where.append("b.quantityRemaining = 0")
    elif availability == "expired":
        where.append("b.quantityRemaining > 0 AND b.expirationDate <= CURDATE()")

    sql = BATCH_SELECT
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY b.expirationDate, b.batchId"
    rows = query(sql, tuple(params))

    medicines = query("SELECT medicineId, medicineName, dosage FROM Medicine ORDER BY medicineName")
    # items of received orders that have not been turned into a batch yet
    waiting = query(
        """SELECT poi.orderItemId, poi.orderId, poi.quantityOrdered, poi.unitCost, po.dateReceived,
                  m.medicineName, m.dosage
           FROM PurchaseOrderItem poi
           JOIN PurchaseOrder po ON po.orderId = poi.orderId
           JOIN Medicine m ON m.medicineId = poi.medicineId
           LEFT JOIN InventoryBatch b ON b.orderItemId = poi.orderItemId
           WHERE po.status = 'Received' AND b.batchId IS NULL
           ORDER BY po.dateReceived, poi.orderItemId"""
    )
    return render_template(
        "batches.html", batches=rows, medicines=medicines, waiting=waiting,
        medicineId=medicineId, availability=availability, expiryFrom=expiryFrom, expiryTo=expiryTo,
    )


@app.route("/batches/add", methods=["POST"])
def addBatch():
    f = request.form
    try:
        batchNumber = (f.get("batchNumber") or "").strip()
        if not batchNumber:
            raise SaleError("Batch number is required.")
        try:
            expiry = date.fromisoformat(f.get("expirationDate") or "")
        except ValueError:
            raise SaleError("Choose an expiration date.")
        with transaction() as cur:
            cur.execute(
                """SELECT poi.orderItemId, poi.medicineId, poi.quantityOrdered, poi.unitCost,
                          po.status, po.dateReceived
                   FROM PurchaseOrderItem poi
                   JOIN PurchaseOrder po ON po.orderId = poi.orderId
                   WHERE poi.orderItemId = %s FOR UPDATE""",
                (f.get("orderItemId"),),
            )
            item = cur.fetchone()
            if not item:
                raise SaleError("Choose a purchase order item.")
            if item["status"] != "Received":
                raise SaleError("Batches can only be created from items of received purchase orders.")
            cur.execute("SELECT 1 FROM InventoryBatch WHERE orderItemId = %s", (item["orderItemId"],))
            if cur.fetchone():
                raise SaleError("That order item already has a batch.")
            cur.execute("SELECT 1 FROM InventoryBatch WHERE batchNumber = %s", (batchNumber,))
            if cur.fetchone():
                raise SaleError(f"Batch number {batchNumber} is already used.")
            qty = to_int(f.get("quantityReceived") or item["quantityOrdered"], "Quantity received")
            if qty > item["quantityOrdered"]:
                raise SaleError(f"Quantity received can't be more than the {item['quantityOrdered']} ordered.")
            if expiry <= item["dateReceived"]:
                raise SaleError(f"Expiration date must be after the date received ({item['dateReceived']}).")
            cur.execute(
                """INSERT INTO InventoryBatch (orderItemId, medicineId, batchNumber, dateReceived,
                                               quantityReceived, quantityRemaining, unitCost, expirationDate)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (item["orderItemId"], item["medicineId"], batchNumber, item["dateReceived"],
                 qty, qty, item["unitCost"], expiry),
            )
        flash("Batch added.", "success")
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
    return redirect(url_for("batches"))


@app.route("/batches/<int:batchId>")
def viewBatch(batchId):
    rows = query(BATCH_SELECT + " WHERE b.batchId = %s", (batchId,))
    if not rows:
        abort(404)
    batch = rows[0]
    order = query(
        """SELECT po.orderId, po.orderDate, po.dateReceived, po.status, s.supplierName, poi.quantityOrdered
           FROM PurchaseOrderItem poi
           JOIN PurchaseOrder po ON po.orderId = poi.orderId
           JOIN Supplier s ON s.supplierId = po.supplierId
           WHERE poi.orderItemId = %s""",
        (batch["orderItemId"],),
    )[0]
    soldItems = query(
        """SELECT i.transactionItemId, i.transactionId, t.transactionDatetime, i.quantitySold, i.unitPrice
           FROM SalesTransactionItem i
           JOIN SalesTransaction t ON t.transactionId = i.transactionId
           WHERE i.batchId = %s
           ORDER BY t.transactionDatetime DESC, i.transactionItemId""",
        (batchId,),
    )
    return render_template("batch_view.html", batch=batch, order=order, soldItems=soldItems)


@app.route("/batches/<int:batchId>/edit")
def editBatch(batchId):
    rows = query(BATCH_SELECT + " WHERE b.batchId = %s", (batchId,))
    if not rows:
        abort(404)
    ordered = query(
        "SELECT quantityOrdered FROM PurchaseOrderItem WHERE orderItemId = %s", (rows[0]["orderItemId"],)
    )[0]["quantityOrdered"]
    return render_template("batch_edit.html", batch=rows[0], ordered=ordered)


@app.route("/batches/<int:batchId>/update", methods=["POST"])
def updateBatch(batchId):
    f = request.form
    try:
        batchNumber = (f.get("batchNumber") or "").strip()
        if not batchNumber:
            raise SaleError("Batch number is required.")
        qty = to_int(f.get("quantityReceived"), "Quantity received")
        try:
            expiry = date.fromisoformat(f.get("expirationDate") or "")
        except ValueError:
            raise SaleError("Choose an expiration date.")
        with transaction() as cur:
            cur.execute(
                """SELECT b.dateReceived, poi.quantityOrdered,
                          b.quantityReceived - b.quantityRemaining AS sold
                   FROM InventoryBatch b
                   JOIN PurchaseOrderItem poi ON poi.orderItemId = b.orderItemId
                   WHERE b.batchId = %s FOR UPDATE""",
                (batchId,),
            )
            b = cur.fetchone()
            if not b:
                raise SaleError("That batch no longer exists.")
            if qty < b["sold"]:
                raise SaleError(f"Quantity received can't be less than the {b['sold']} already sold from this batch.")
            if qty > b["quantityOrdered"]:
                raise SaleError(f"Quantity received can't be more than the {b['quantityOrdered']} ordered.")
            if expiry <= b["dateReceived"]:
                raise SaleError(f"Expiration date must be after the date received ({b['dateReceived']}).")
            cur.execute(
                "SELECT 1 FROM InventoryBatch WHERE batchNumber = %s AND batchId <> %s", (batchNumber, batchId)
            )
            if cur.fetchone():
                raise SaleError(f"Batch number {batchNumber} is already used.")
            # quantity remaining follows from what was received and what has already been sold
            cur.execute(
                """UPDATE InventoryBatch
                   SET batchNumber = %s, expirationDate = %s, quantityReceived = %s,
                       quantityRemaining = %s, unitCost = %s
                   WHERE batchId = %s""",
                (batchNumber, expiry, qty, qty - b["sold"], f["unitCost"], batchId),
            )
        flash("Batch updated.", "success")
        return redirect(url_for("viewBatch", batchId=batchId))
    except (Error, SaleError) as e:
        flash(err_text(e), "danger")
        return redirect(url_for("editBatch", batchId=batchId))


@app.route("/batches/<int:batchId>/delete", methods=["POST"])
def deleteBatch(batchId):
    return run("DELETE FROM InventoryBatch WHERE batchId = %s", (batchId,), "Batch deleted.", "batches")


# ---------------------------------------------------------------------------------------
# Sales performance report: one overview for the month and year the user picks
# ---------------------------------------------------------------------------------------
@app.route("/reports/sales-performance")
def salesPerformanceReport():
    years = [
        r["year"] for r in query(
            "SELECT DISTINCT YEAR(transactionDatetime) AS year FROM SalesTransaction ORDER BY year DESC")
    ]
    months = [(i, calendar.month_name[i]) for i in range(1, 13)]
    month = request.args.get("month", type=int)
    year = request.args.get("year", type=int)
    summary = None

    if month is not None and year is not None:
        if month not in range(1, 13) or year not in years:
            flash("Choose a month and year from the lists.", "danger")
        else:
            summary = query(
                """SELECT COUNT(DISTINCT t.transactionId) AS transactions,
                          COALESCE(SUM(i.quantitySold), 0) AS unitsSold,
                          COALESCE(SUM(i.quantitySold * i.unitPrice), 0) AS revenue,
                          COALESCE(SUM(i.quantitySold * b.unitCost), 0) AS cost
                   FROM SalesTransaction t
                   LEFT JOIN SalesTransactionItem i ON i.transactionId = t.transactionId
                   LEFT JOIN InventoryBatch b ON b.batchId = i.batchId
                   WHERE MONTH(t.transactionDatetime) = %s AND YEAR(t.transactionDatetime) = %s""",
                (month, year),
            )[0]
            # income = revenue minus what the medicines sold had cost to buy
            summary["income"] = summary["revenue"] - summary["cost"]
            summary["average"] = summary["revenue"] / summary["transactions"] if summary["transactions"] else 0
            summary["margin"] = summary["income"] / summary["revenue"] * 100 if summary["revenue"] else 0

    return render_template(
        "sales_performance_report.html", years=years, months=months, month=month, year=year,
        monthName=calendar.month_name[month] if month in range(1, 13) else None, summary=summary,
    )


if __name__ == "__main__":
    app.run(debug=True)
