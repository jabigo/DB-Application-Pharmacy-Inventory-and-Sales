import os
from datetime import date, timedelta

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


def get_conn():
    return mysql.connector.connect(**DB_CONFIG)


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
        flash(e.msg, "danger")
    finally:
        conn.close()
    return redirect(url_for(back_to))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/medicines")
def medicines():
    rows = query("SELECT * FROM vwMedicineStock ORDER BY medicineName")
    return render_template("medicines.html", medicines=rows)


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


@app.route("/sales/new", methods=["GET", "POST"])
def new_sale():
    if request.method == "POST":
        try:
            medicine_id = int(request.form["medicineId"])
            quantity = int(request.form["quantity"])
            payment = request.form["paymentMethod"]
            conn = get_conn()
            try:
                # the stored procedure does the real work (FEFO batch, triggers, transaction)
                result = conn.cursor().callproc("recordSale", (medicine_id, quantity, payment, 0))
                flash(f"Sale #{result[3]} recorded.", "success")
            finally:
                conn.close()
        except ValueError:
            flash("Enter the quantity as a whole number.", "danger")
        except Error as e:
            flash(e.msg, "danger")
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
    today = date.today()
    expected_delivery = today + timedelta(days=7)
    return run(
        """INSERT INTO PurchaseOrder (supplierId, orderDate, expectedDeliveryDate, dateReceived, status)
           VALUES (%s, %s, %s, %s, %s)""",
        (f["supplierId"], today, expected_delivery, None, "Pending"),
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
    return render_template("purchase_order.html", order=rows[0], items=items)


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
    return run(
        """INSERT INTO PurchaseOrderItem (orderId, medicineId, quantityOrdered, unitCost)
           VALUES (%s, %s, %s, %s)""",
        (f["orderId"], f["medicineId"], f["quantityOrdered"], f["unitCost"]),
        "Item added.",
        "purchaseOrderItems",
    )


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


if __name__ == "__main__":
    app.run(debug=True)
